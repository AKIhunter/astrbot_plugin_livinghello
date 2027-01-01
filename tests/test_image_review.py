"""发图后追问：带角色卡与上下文问对方感受，不替对方评价画面。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import images.guard_image_review as review


class _Event:
    unified_msg_origin = "test:FriendMessage:one"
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


def _service(provider, *, card="", manager=None):
    plugin = SimpleNamespace(
        config={"prompt_image_review_enabled": True, "understand_image_enabled": True},
        logger=SimpleNamespace(warning=lambda *a, **k: None))
    context = SimpleNamespace(
        persona_manager=None,
        conversation_manager=manager,
        get_using_provider_async=AsyncMock(return_value=provider))
    return SimpleNamespace(plugin=plugin, values={"character_card": card}, context=context)


def _text(sent_chain):
    return "".join(getattr(c, "text", "") for c in sent_chain)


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

    def test_review_text_migrates_legacy_default_to_question(self):
        legacy = next(iter(review.LEGACY_REVIEW_TEXTS))
        plugin = SimpleNamespace(config={"prompt_image_review_text": legacy})
        self.assertEqual(review.review_text(plugin), review.DEFAULT_REVIEW_TEXT)
        self.assertIn("问问他觉得这张拍得怎么样", review.DEFAULT_REVIEW_TEXT)
        self.assertNotIn("只输出那一句话或 SKIP", review.DEFAULT_REVIEW_TEXT)
        custom = SimpleNamespace(config={"prompt_image_review_text": "用你自己的话问一句。"})
        self.assertEqual(review.review_text(custom), "用你自己的话问一句。")
        self.assertEqual(review.review_text(SimpleNamespace(config={})), review.DEFAULT_REVIEW_TEXT)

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

    async def test_review_prompt_includes_dialogue_request_and_card(self):
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
            completion_text="换成这身了，你觉得这张怎么样？")))
        history = json.dumps([
            {"role": "user", "content": "讲个笑话"},
            {"role": "assistant", "content": "从前有个程序员"},
            {"role": "user", "content": "换套新的，照你发的样式来"},
            {"role": "assistant", "content": "行，我这就去拍。"},
        ], ensure_ascii=False)
        manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="cid-1"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(history=history)))
        service = _service(provider, card=self.card, manager=manager)
        event = _Event()
        event.message_str = ""
        pending = {"path": str(self.path), "request_id": "r1", "uses_character_card": True,
                   "user_request": "换套新的，照你发的样式来",
                   "original_prompt": "白色蕾丝吊带连体衣，坐在地毯上脚朝镜头"}
        with patch.object(review, "_vision_summary", AsyncMock(
                return_value="白发少女坐在床上，身后有白色鳞片长尾")):
            await review.maybe_review(service, event, pending)
        prompt = provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("最近的对话", prompt)
        self.assertIn("对方：换套新的，照你发的样式来", prompt)
        self.assertIn("你：行，我这就去拍。", prompt)
        self.assertIn("用户刚才说：换套新的，照你发的样式来", prompt)
        self.assertIn("用户这次想要的画面：白色蕾丝吊带连体衣", prompt)
        self.assertIn("刚发出的照片画面：", prompt)
        self.assertIn("角色固定设定", prompt)
        self.assertIn("龙尾", prompt)
        self.assertEqual(len(event.sent), 1)
        self.assertIn("这张怎么样", _text(event.sent[0]))

    async def test_review_uses_request_when_no_live_user_text(self):
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
                completion_text="你看看这张拍得满意吗？")))
        service = _service(provider, card="")
        event = _Event()
        pending = {"path": str(self.path), "request_id": "r2", "uses_character_card": False,
                   "user_request": "照这个样式换一套", "original_prompt": "黑色蕾丝睡裙"}
        with patch.object(review, "_vision_summary", AsyncMock(return_value="女生坐在地毯上")):
            await review.maybe_review(service, event, pending, user_text="")
        prompt = provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("用户刚才说：照这个样式换一套", prompt)
        self.assertIn("用户这次想要的画面：黑色蕾丝睡裙", prompt)

    async def test_review_prompt_skips_card_for_other_subject(self):
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
            completion_text="你看这张拍得还行吗？")))
        service = _service(provider, card=self.card)
        event = _Event()
        with patch.object(review, "_vision_summary", AsyncMock(return_value="一只橘猫趴在窗台")):
            await review.maybe_review(service, event, {
                "path": str(self.path), "request_id": "r3", "uses_character_card": False},
                user_text="画只猫")
        prompt = provider.text_chat.await_args.kwargs["prompt"]
        self.assertNotIn("角色固定设定", prompt)
        self.assertNotIn("龙尾", prompt)
        self.assertIn("橘猫", prompt)
        self.assertEqual(len(event.sent), 1)

    async def test_review_skip_or_empty_sends_question_fallback(self):
        for reply in ("SKIP", "skip 这张", ""):
            provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
                completion_text=reply)))
            service = _service(provider, card="")
            event = _Event()
            with patch.object(review, "_vision_summary", AsyncMock(return_value="一只橘猫趴在窗台")):
                await review.maybe_review(service, event, {
                    "path": str(self.path), "request_id": "r4", "uses_character_card": False},
                    user_text="画只猫")
            self.assertEqual(len(event.sent), 1, reply)
            self.assertIn(review.FALLBACK_QUESTION, _text(event.sent[0]))


if __name__ == "__main__":
    unittest.main()
