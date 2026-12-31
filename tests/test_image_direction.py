"""Exercise the image job and persistence with zero external model requests."""
import json
import time
from pathlib import Path
import unittest
from unittest.mock import AsyncMock

from astrbot.api.message_components import Reply
import test_image_generation as fixtures
from images.guard_image_contract import IMAGE_SUBJECT
from images.guard_image_settings import IMAGE_CONVERSATION
from images.guard_image_text import PromptTextUnavailable
from images.guard_image_rule_editor import get, save
from reply.guard_native_reply import NativeReplyError

INTENT = "女生穿蓝色外套坐在窗边长椅上抬腿，全身，随手拍"
DRAFT = "全身随手拍，女生穿蓝色外套坐在窗边长椅，右脚踩地，左膝抬高靠窗。"
REPAIR = "全身随手拍，女生穿蓝色外套坐在窗边长椅，右脚踩地，左膝抬高，两个膝盖前后错开。"
CORRECTION = "把承重腿与抬起的腿前后错开，分别写出两个膝盖的位置"


class ImageDirectionTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp
    deliver = fixtures.ImageGenerationTests.deliver

    def event(self, mid, text=INTENT, conversation="isolated"):
        e = fixtures.Event(mid)
        e.message_str = text
        e.set_extra("livingemotion:context", {"persona_id": "test"})
        e.set_extra(IMAGE_CONVERSATION, conversation)
        e.set_extra(IMAGE_SUBJECT, "other")
        return e

    async def generate_and_send(self, e, prompt=INTENT):
        answer = await self.service.generate(e, prompt)
        self.assertIn("照片已经拍好了", answer)
        rid = e.get_extra("_livinghello_pending_image")["request_id"]
        await self.deliver(e)
        e.send.assert_awaited_once()
        return rid

    def test_plain_kneeling_request_gets_specific_rule_without_closeup_assumption(self):
        direction = self.service.direction
        for text in ("跪着看看脚底", "跪着看看脚底，转头看镜头"):
            _, tags, selected = direction.select(text, "livinghello")
            self.assertNotIn("closeup", tags)
            self.assertEqual({r["id"] for r in selected},
                             {"figure-position", "kneeling-sole-angle", "wide-or-supported-camera-default"})
            self.assertTrue(direction.view_request(text))
        for text in ("跪着脚底朝哪", "我自己跪着看看脚底", "跪着脚底怎么拍", "我想看看一只杯子"):
            self.assertFalse(direction.view_request(text))
        self.assertTrue(direction.view_request("请生成一张后置摄像头对着全身镜自拍的照片"))
        _, _, selected = direction.select("跪姿，脚底特写", "livinghello")
        self.assertEqual({r["id"] for r in selected},
                         {"kneeling-sole-angle", "wide-or-supported-camera-default", "explicit-precedence"})
        self.assertEqual(direction.select("拍一双鞋的鞋底", "other")[2], [])

    def test_camera_branches_preserve_explicit_lens_over_tool_guesses(self):
        choose = self.service.direction.select
        cases = (
            ("用前置自拍拍全身", "后置对着镜子拍人物全身", "front-camera-selfie"),
            ("用后置对着镜子拍全身", "前置自拍", "rear-camera-mirror"),
            ("后置定时拍", "镜自拍", "rear-camera-fixed"),
            ("日常自拍", "", "everyday-front-camera-default"),
            ("对镜头微笑自拍", "", "everyday-front-camera-default"),
            ("全身自拍", "", "wide-or-supported-camera-default"),
        )
        modes = {case[2] for case in cases}
        for source, guess, camera in cases:
            with self.subTest(source=source):
                _, _, rules = choose(guess or source, "livinghello", source)
                self.assertEqual(modes.intersection(r["id"] for r in rules), {camera})

    async def test_kneel_and_lean_draft_receives_user_pose_as_well_as_tool_guess(self):
        source = "我想看看你跪着 趴着 拍给我看看你的脚底，穿日常套装"
        tool_text = "跪坐，抬起一只脚对镜头，半身"
        draft = "后置定时拍，穿日常套装，双膝跪在垫上，上身前俯，脚底从斜后方取景。"
        event = self.event("lean", source)
        event.set_extra(IMAGE_SUBJECT, "livinghello")
        self.service.prompt_text.complete = text = AsyncMock(return_value=json.dumps({"prompt": draft}))
        await self.generate_and_send(event, tool_text)
        data = text.await_args.args[3]
        self.assertEqual(data["intent"], tool_text)
        self.assertEqual(data["user_request"], source)
        self.assertIn("kneel-lean-compatible", {r["id"] for r in data["rules"]})
        self.assertIn("wide-or-supported-camera-default", {r["id"] for r in data["rules"]})
        self.assertEqual(self.service._request.await_args.args[2], draft)

    async def test_editor_terms_control_runtime_even_when_tool_paraphrases_user(self):
        original = get(self.service, "scene")
        table = json.loads(original["text"])
        table["matchers"]["tags"]["custom-frame"] = {
            "person_only": False, "all_of": [["试验构图词甲", "试验构图词乙"], ["试验机位词"]],
        }
        table["rules"].append({"id": "editable-frame", "scenes": ["custom-frame"], "unless": [],
                               "guidance": "这是一条测试时新增的画面建议。"})
        save(self.service, {"kind": "scene", "version": original["version"],
                            "text": json.dumps(table, ensure_ascii=False)})
        paraphrase = "一件衣服挂在窗边"
        self.service.prompt_text.complete = text = AsyncMock(
            return_value=json.dumps({"prompt": paraphrase}))
        no_match = "不要试验构图词乙、试验机位词"
        await self.generate_and_send(self.event("miss", no_match), paraphrase)
        text.assert_not_awaited()
        await self.generate_and_send(self.event("hit", "试验构图词乙、试验机位词"), paraphrase)
        self.assertEqual([r["id"] for r in text.await_args.args[3]["rules"]], ["editable-frame"])

    async def test_only_matched_rules_and_confirmed_experience_reach_text_provider(self):
        self.service.values["daily_limit"] = 10
        self.service.prompt_text.complete = text = AsyncMock(
            side_effect=[json.dumps({"prompt": DRAFT}), json.dumps({"prompt": REPAIR, "correction": CORRECTION}),
                         json.dumps({"prompt": REPAIR}), json.dumps({"prompt": DRAFT})])
        rid = await self.generate_and_send(self.event("one"))
        data = text.await_args.args[3]
        self.assertEqual({r["id"] for r in data["rules"]},
                         {"figure-position", "wide-or-supported-camera-default",
                          "everyday-snapshot", "explicit-precedence"})
        self.assertEqual(self.service._request.await_args.args[2], DRAFT)
        self.assertEqual(data["confirmed_corrections"], [])
        await self.generate_and_send(self.event("object", "画一只杯子"), "画一只杯子")
        text.assert_awaited_once()

        denied = await self.service.apply_feedback(
            self.event("different-chat", "双腿连住了", "other-chat"), "record", rid, "双腿连住了", "other")
        self.assertIn("哪张", denied)
        report = self.event("report", "双腿连住了")
        self.assertIn("没有重画", await self.service.apply_feedback(report, "record", rid, "双腿连住了", "other"))
        self.assertIn("已登记", await self.service.apply_feedback(report, "record", rid, "双腿连住了", "other"))
        self.assertEqual(self.service._request.await_count, 2)
        text.assert_awaited_once()

        redraw = self.event("redraw", "两条腿分开一点，重新画")
        await self.service.apply_feedback(redraw, "redraw", rid, "两条腿分开一点", "other")
        self.assertEqual(self.service._request.await_count, 3)
        self.assertIn("revision", text.await_args.args[3])
        successor = redraw.get_extra("_livinghello_pending_image")["request_id"]
        await self.deliver(redraw)
        await self.generate_and_send(self.event("before-confirm"))
        self.assertEqual(text.await_args.args[3]["confirmed_corrections"], [])
        confirmed = await self.service.apply_feedback(
            self.event("confirm", "这张修好了"), "confirm", successor, "腿修好了", "other")
        self.assertIn("修正有效", confirmed)
        await self.generate_and_send(self.event("after-confirm"))
        self.assertEqual(text.await_args.args[3]["confirmed_corrections"], [CORRECTION])
        self.assertEqual(self.service._request.await_count, 5)
        self.assertEqual(self.service.used(), 5)
        with self.service.feedback.connect() as db:
            stored = " ".join(map(str, db.execute("SELECT * FROM feedback").fetchall()))
            self.assertNotIn("两条腿分开一点", stored)
            self.assertNotIn(str(self.output), stored)

    async def test_first_image_survives_text_timeout_and_redraw_does_not_resend(self):
        self.service.prompt_text.complete = AsyncMock(
            side_effect=PromptTextUnavailable("prompt_text_result_unknown"))
        rid = await self.generate_and_send(self.event("one"))
        self.assertEqual(self.service._request.await_args.args[2], INTENT)
        await self.service.apply_feedback(self.event("repair", "再画一次，双腿分开"), "redraw", rid, "分开双腿", "other")
        self.service._request.assert_awaited_once()
        self.assertIsNone(self.service.quota_reason())
        self.assertEqual(len(self.service._inflight_images), 0)

    async def test_verified_reply_disambiguates_recent_images(self):
        first = self.event("one", "画杯子")
        first.set_extra("_livinghello_sent_image_message_id", "1001")
        rid = await self.generate_and_send(first, "画杯子")
        await self.generate_and_send(self.event("two", "画书"), "画书")
        report = self.event("report", "颜色画错了")
        self.assertIsNone(self.service.feedback_target(report, None))
        report.images = [Reply(id="1001")]
        self.assertEqual(self.service.feedback_target(report, None)["request_id"], rid)
        report.images = [Reply(id="9999")]
        self.assertIsNone(self.service.feedback_target(report, rid))

    def test_editor_validates_atomic_updates_and_rejects_stale_files(self):
        scene = get(self.service, "scene")
        mapping = get(self.service, "mapping")
        data = json.loads(scene["text"])
        data["rules"][0]["guidance"] = "测试规则：把两条腿前后错开。"
        edited = save(self.service, {k: v for k, v in
                      {"kind": "scene", "text": json.dumps(data, ensure_ascii=False), "version": scene["version"]}.items()})
        self.assertEqual(edited["source"], "file")
        self.assertEqual(get(self.service, "mapping"), mapping)
        self.assertEqual(self.service.direction.select(INTENT, "other")[2][0]["guidance"], data["rules"][0]["guidance"])
        for content, version, status in (("{\n", edited["version"], 422), (scene["text"], scene["version"], 409)):
            with self.assertRaises(NativeReplyError) as raised:
                save(self.service, {"kind": "scene", "text": content, "version": version})
            self.assertEqual(raised.exception.status, status)
        self.assertEqual(get(self.service, "scene"), edited)
        (Path(self.folder.name) / "image_prompt_rules.json").symlink_to("/tmp/not-a-plugin-rule.json")
        with self.assertRaises(NativeReplyError) as raised:
            get(self.service, "mapping")
        self.assertEqual(raised.exception.status, 403)

    def test_expiry_and_explicit_disproof_remove_confirmed_correction(self):
        repo = self.service.feedback
        for key in ("invalidated", "expired"):
            repo.add(key, "scope", key, "anatomy", "m", "figure", "v")
            repo.link(key, key + "-sent", CORRECTION, "m", "figure", "v")
            self.assertTrue(repo.confirm("scope", key + "-sent", "v"))
        repo.add("later", "scope", "invalidated-sent", "anatomy", "m", "figure", "v")
        with repo.connect() as db:
            db.execute("UPDATE feedback SET confirmed=? WHERE key='expired'", (time.time() - 31 * 86400,))
        self.assertEqual(repo.learned("scope", "m", "figure", "v"), [])
