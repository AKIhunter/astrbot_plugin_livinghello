"""生图后点评：角色卡进入看图描述与点评提示词，避免把龙尾等设定部位认成别的东西。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import images.guard_image_review as review


class _Event:
    unified_msg_origin = "test:friend:one"
    message_str = "换一套衣服拍"

    def __init__(self):
        self.extra = {}
        self.sent = []

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    async def send(self, chain):
        self.sent.append(chain)

    def chain_result(self, chain):
        return chain


class ImageReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "shot.png"
        self.path.write_bytes(b"\x89PNG\r\n\x1a\nxx")
        self.card = ("22岁成年女性，银白色长发，淡紫色眼眸；头顶一对白色龙角，"
                     "背后一对白色龙翼自然收拢，身后一条覆有白鳞的龙尾。")

    def test_character_card_only_for_self_images(self):
        service = SimpleNamespace(values={"character_card": self.card})
        self.assertEqual(review._character_card(service, {"uses_character_card": True}), self.card)
        self.assertEqual(review._character_card(service, {"uses_character_card": False}), "")
        self.assertEqual(review._character_card(service, {}), "")

    async def test_vision_summary_tells_character_names(self):
        vision = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
            completion_text="白发少女坐在床上，身后盘着白色鳞片龙尾")))
        plugin = SimpleNamespace(config={}, _understanding=lambda: SimpleNamespace(
            resolve=AsyncMock(return_value=(vision, {}))))
        service = SimpleNamespace(plugin=plugin)
        target = SimpleNamespace(model="vision-model", provider=vision)
        with patch("images.guard_vision_choice.effective_vision_for", return_value="vis"), \
                patch("images.guard_media.image_target", return_value=target):
            summary = await review._vision_summary(service, _Event(), str(self.path), self.card)
        self.assertIn("龙尾", summary)
        prompt = vision.text_chat.await_args.kwargs["prompt"]
        self.assertIn("头顶一对白色龙角", prompt)
        self.assertIn("不要用其他动物或物品代替", prompt)

    async def test_review_prompt_includes_character_card_for_self_image(self):
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
            completion_text="银发和角饰好衬你，龙尾盘着很有范。")))
        plugin = SimpleNamespace(
            config={"prompt_image_review_enabled": True, "understand_image_enabled": True},
            logger=SimpleNamespace(warning=lambda *a, **k: None))
        service = SimpleNamespace(
            plugin=plugin, values={"character_card": self.card},
            context=SimpleNamespace(
                persona_manager=None,
                get_using_provider_async=AsyncMock(return_value=provider)))
        event = _Event()
        with patch.object(review, "_vision_summary", AsyncMock(
                return_value="白发少女坐在床上，身后有白色鳞片长尾")):
            await review.maybe_review(service, event, {
                "path": str(self.path), "request_id": "r1", "uses_character_card": True},
                user_text="换一套衣服拍")
        prompt = provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("角色固定设定", prompt)
        self.assertIn("龙尾", prompt)
        self.assertIn("用户刚才说：换一套衣服拍", prompt)
        self.assertEqual(len(event.sent), 1)
        text = "".join(getattr(c, "text", "") for c in event.sent[0])
        self.assertIn("龙尾", text)

    async def test_review_prompt_skips_card_for_other_subject(self):
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
            completion_text="SKIP")))
        plugin = SimpleNamespace(
            config={"prompt_image_review_enabled": True, "understand_image_enabled": True},
            logger=SimpleNamespace(warning=lambda *a, **k: None))
        service = SimpleNamespace(
            plugin=plugin, values={"character_card": self.card},
            context=SimpleNamespace(
                persona_manager=None,
                get_using_provider_async=AsyncMock(return_value=provider)))
        event = _Event()
        with patch.object(review, "_vision_summary", AsyncMock(return_value="一只橘猫趴在窗台")):
            await review.maybe_review(service, event, {
                "path": str(self.path), "request_id": "r2", "uses_character_card": False},
                user_text="画只猫")
        prompt = provider.text_chat.await_args.kwargs["prompt"]
        self.assertNotIn("角色固定设定", prompt)
        self.assertNotIn("龙尾", prompt)
        self.assertEqual(event.sent, [])


if __name__ == "__main__":
    unittest.main()
