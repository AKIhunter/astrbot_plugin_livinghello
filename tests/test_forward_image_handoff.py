"""合并转发从图片理解到主回复的离线回归。"""
import asyncio
import base64
import io
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image
from astrbot.api.message_components import Plain
from test_context_policy import output
from test_gate import GateEvent, gate_config, plugin
from test_multimodal import NEED_IMAGE, Provider
from test_understanding import component


URLS = [f"https://example.invalid/old-{i}.png" for i in (1, 2, 3)]
NEW_URL = "https://example.invalid/fresh-2.png"
UNRELATED = "https://example.invalid/other.png"


def pixels(color):
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


class ForwardHandoffTest(unittest.IsolatedAsyncioTestCase):
    async def arrange(self, text="", *, judge=output(), vision_response=None, reply_vision=True,
                      aggregate=None):
        self.picture1, self.picture2, self.picture3 = map(pixels, ("red", "green", "blue"))
        self.guard = plugin(gate_config(
            expression_takeover_enabled=True, understand_image_enabled=True,
            classifier_provider_id="classifier", vision_shared_provider_id="visual"))
        self.classifier = Provider(judge, model="judge")
        observations = json.dumps({"images": [
            {"image": 1, "summary": "看见红色", "uncertainty": "", "needs_original": True},
            {"image": 2, "summary": "没发送过的图不能被认领", "uncertainty": "", "needs_original": False},
            {"image": 3, "summary": "看见蓝色", "uncertainty": "", "needs_original": False},
        ]}, ensure_ascii=False)
        observations = aggregate or observations
        self.vision = Provider(observations, observations, model="qwen3-vl")
        self.guard.context = SimpleNamespace(
            get_provider_by_id={"classifier": self.classifier, "visual": self.vision}.get,
            get_using_provider_async=AsyncMock(return_value=Provider(
                model="qwen3-vl" if reply_vision else "deepseek-chat",
                modalities=["image"] if reply_vision else ["text"])),
        )
        forward = component("Forward", nodes=[
            {"name": "原作者", "content": [
                {"type": "image", "data": {"url": url, "file": f"file-{i}"}}
                for i, url in enumerate(URLS, 1)]}])
        self.event = GateEvent(text, mentions=([Plain(text)] if text else []) + [forward])
        self.event.message_obj = SimpleNamespace(message=self.event.get_messages())
        self.event.bot = SimpleNamespace(call_action=AsyncMock(return_value={"url": NEW_URL}))
        self.req = SimpleNamespace(prompt=text, image_urls=[UNRELATED, *URLS],
                                   extra_user_content_parts=[])

        async def prepare(_, event, url, source, **kwargs):
            if url == URLS[1]:
                return "", "图二 OCR 文字", "TimeoutError"
            if url == URLS[0]:
                await asyncio.sleep(0)  # 图片即使乱序完成，编号也不能改。
                return self.picture1, "", ""
            return self.picture3, "", ""

        self.reader = self.guard._understanding()
        with patch("images.guard_image_evidence.prepare_image", side_effect=prepare) as download:
            await self.reader.attach(self.event, self.req)
        self.assertEqual(download.await_count, 3)
        self.observation = self.event.get_extra("_livinghello_understanding")
        if vision_response is not None:
            self.vision = Provider(vision_response, model="qwen3-vl")
            old = self.guard.context.get_provider_by_id
            self.guard.context.get_provider_by_id = lambda name: self.vision if name == "visual" else old(name)

    def image_parts(self):
        parts = self.req.extra_user_content_parts
        return [(parts[i - 1].text, part.image_url.url)
                for i, part in enumerate(parts) if getattr(part, "type", "") == "image_url"]

    def prompts(self):
        return "\n".join(getattr(part, "text", "") for part in self.req.extra_user_content_parts)

    async def test_partial_forward_uses_known_picture_and_ocr_without_second_fetch(self):
        await self.arrange()
        await self.guard.guard_llm_request(self.event, self.req)
        with patch("images.guard_image_evidence.download_image", AsyncMock()) as download:
            await self.guard.fit_final_request_images(self.event, self.req)
            download.assert_not_awaited()
        self.assertFalse(self.event.stopped)
        self.assertEqual(len(self.classifier.requests), 1)
        self.assertEqual(len(self.vision.requests), 2)  # 仅输入理解的两批。
        self.assertEqual(self.req.image_urls, [UNRELATED])
        self.assertEqual(len(self.image_parts()), 1)
        self.assertIn("图片1", self.image_parts()[0][0])
        self.assertEqual(self.image_parts()[0][1], self.observation.forward_images[0].data)
        image_part = next(p for p in self.req.extra_user_content_parts if p.type == "image_url")
        self.assertTrue(image_part.model_dump_for_context()["_no_save"])
        self.assertIn("[合并转发·图片2", self.prompts())
        self.assertIn("图二 OCR 文字", self.prompts())
        self.assertIn("未提供可核验的画面", self.prompts())
        self.assertIn("[合并转发·图片3", self.prompts())
        self.assertEqual(self.observation.forward_images[1].summary, "")
        self.event.bot.call_action.assert_not_awaited()

    async def test_gate_visual_escalation_only_sees_prepared_pictures(self):
        await self.arrange(judge=NEED_IMAGE, vision_response=output())
        await self.guard.guard_llm_request(self.event, self.req)
        self.assertFalse(self.event.stopped)
        self.assertEqual(len(self.classifier.requests), 1)
        self.assertEqual(self.vision.requests[0]["image_urls"], [
            self.observation.forward_images[i].data for i in (0, 2)])
        self.assertIn("图片3", self.vision.requests[0]["prompt"])

    async def test_named_picture_refreshes_only_missing_item_once(self):
        await self.arrange("帮我看看第二张图是什么")
        await self.guard.guard_llm_request(self.event, self.req)
        with patch("images.guard_image_evidence.download_image",
                   AsyncMock(return_value=self.picture2)) as download:
            await self.guard.fit_final_request_images(self.event, self.req)
            await self.guard.fit_final_request_images(self.event, self.req)
            download.assert_awaited_once_with(NEW_URL)
        self.event.bot.call_action.assert_awaited_once_with("get_image", file="file-2")
        self.assertEqual(self.req.image_urls, [UNRELATED])
        self.assertEqual(len(self.image_parts()), 2)
        self.assertIn("图片2", self.image_parts()[1][0])
        self.assertEqual(self.image_parts()[1][1], self.observation.forward_images[1].data)
        self.assertIn("图二 OCR 文字", self.prompts())
        self.assertEqual(len(self.classifier.requests), 1)

    async def test_expired_budget_or_text_model_uses_ocr_without_refresh(self):
        for reply_vision in (False, True):
            with self.subTest(reply_vision=reply_vision):
                await self.arrange("第二张是什么", reply_vision=reply_vision)
                if reply_vision:
                    self.event.set_extra("_livinghello_understanding_deadline", time.monotonic() - 1)
                await self.guard.guard_llm_request(self.event, self.req)
                await self.guard.fit_final_request_images(self.event, self.req)
                self.event.bot.call_action.assert_not_awaited()
                self.assertFalse(self.event.stopped)
                self.assertIn("图二 OCR 文字", self.prompts())
                self.assertEqual(len(self.image_parts()), int(reply_vision))

    async def test_refresh_that_returns_old_address_keeps_only_successful_picture(self):
        await self.arrange("请描述图片2")
        self.event.bot.call_action.return_value = {"url": URLS[1]}
        await self.guard.guard_llm_request(self.event, self.req)
        with patch("images.guard_image_evidence.download_image", AsyncMock()) as download:
            await self.guard.fit_final_request_images(self.event, self.req)
            download.assert_not_awaited()
        self.event.bot.call_action.assert_awaited_once()
        self.assertFalse(self.event.stopped)
        self.assertEqual(self.req.image_urls, [UNRELATED])
        self.assertEqual(len(self.image_parts()), 1)
        self.assertIn("图二 OCR 文字", self.prompts())

    async def test_aggregate_observation_is_not_misattributed_to_individual_image(self):
        await self.arrange(aggregate="这批照片整体偏暗")
        await self.guard.guard_llm_request(self.event, self.req)
        await self.guard.fit_final_request_images(self.event, self.req)
        self.assertIn("这批照片整体偏暗", self.prompts())
        self.assertNotIn("画面观察：这批照片整体偏暗", self.prompts())
        self.assertEqual([label.split("；")[0] for label, _ in self.image_parts()],
                         ["[合并转发·图片1", "[合并转发·图片3"])
