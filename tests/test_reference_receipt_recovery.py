"""引用成图宿主本地化失败时的回执找回、reference_missing 失败归类与补引用 prompt。"""
import json
import logging
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import asyncio
from unittest.mock import AsyncMock, patch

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
        event.set_extra("_livinghello_image_persona", "test-persona")
        event.set_extra("_livinghello_fragment_sources", (event,))
        return event

    def save_sent_receipt(self, request_id, platform_message_id, path):
        with self.service._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO image_receipts(request_id, scope, status, payload, updated, settled) "
                "VALUES(?,?,?,?,?,?)",
                (request_id, self.service.receipt_scope(self.quoted_event()), "sent", json.dumps({
                    "request_id": request_id, "status": "sent",
                    "platform_message_id": platform_message_id,
                    "path": str(path)}, ensure_ascii=False), time.time(), 1))

    def test_private_original_requires_unique_recent_image_in_same_dialogue(self):
        def attach(mid, stamp, pieces, cid="one", sender="user-one"):
            event = Event(mid, pieces)
            event.message_obj.timestamp = stamp
            event.get_sender_id = lambda: sender
            event.set_extra("_livinghello_image_persona", "test-persona")
            self.service.attach_receipts(event, SimpleNamespace(
                conversation=SimpleNamespace(cid=cid), contexts=[]))
            return event

        first = Image(file="photo.png")
        attach("image", 1000, [first])
        for mid, stamp, cid, sender in (("late", 1601, "one", "user-one"),
                                        ("other", 1100, "two", "user-one"),
                                        ("sender", 1100, "one", "user-two")):
            ev = attach(mid, stamp, [], cid, sender)
            self.assertEqual(self.service.material_choices.recent_at_message(ev), [])
        event = attach("request", 1600, [Plain("把窗帘改成蓝色")])
        args = dict(material_choice="choose", prompt="蓝色窗帘")
        self.assertIsNone(self.service.material_choices.resolve(event, args))
        self.assertIs(event.get_extra(SELECTED).image, first)
        attach("another", 1600, [Image(file="other.png")])
        ambiguous = attach("multi", 1600, [])
        self.assertTrue(self.service.material_choices.resolve(ambiguous, args))
        self.assertIsNone(ambiguous.get_extra(SELECTED))

    def test_material_after_text_resumes_only_in_window(self):
        for elapsed in (599, 601):
            choices = Choices()
            text, image = Event("text"), Event("img", [Image(file="a.png")])
            for event in (text, image):
                event.set_extra(CID, "cid")
            with patch("images.reference_choice.time.monotonic", return_value=100):
                choices.unreadable(text, "换蓝色窗帘", "other")
            args = {"material_choice": "resume"}
            with patch("images.reference_choice.time.monotonic", return_value=100 + elapsed):
                outcome = choices.resolve(image, args)
            self.assertEqual(outcome is None, elapsed == 599)
            self.assertEqual(args.get("prompt"), "换蓝色窗帘" if elapsed == 599 else None)

    def test_direct_image_with_mislabeled_quoted_source_uses_unique_image(self):
        # 2027-01-02 04:08 线上：用户消息直接附带图片，主模型把 material_source 误填 quoted；
        # 本轮只有一张素材时不应因来源标签把改图挡回要求引用。
        choices = Choices()
        event = Event(mid="m-direct", components=[Plain(text="按这个样式的换一套衣服"), Image(file="photo.png")])
        event.set_extra("_livinghello_fragment_sources", (event,))
        args = {"material_choice": "choose", "material_source": "quoted",
                "use_reference": True, "prompt": "按这个样式的换一套衣服"}
        self.assertIsNone(choices.resolve(event, args))
        selected = event.get_extra(SELECTED)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.kind, "direct")
        self.assertTrue(args["use_reference"])

    def test_two_direct_images_with_quoted_source_still_asks(self):
        choices = Choices()
        event = Event(mid="m-two", components=[
            Plain(text="照这个拍"), Image(file="a.png"), Image(file="b.png")])
        event.set_extra("_livinghello_fragment_sources", (event,))
        args = {"material_choice": "choose", "material_source": "quoted",
                "use_reference": True, "prompt": "照这个拍"}
        self.assertIn("未生图", choices.resolve(event, args))
        self.assertIsNone(event.get_extra(SELECTED))

    def test_quoted_source_with_single_quoted_image_still_uses_quoted(self):
        # 来源标签正确时仍按 quoted 取，不受宽松回退影响。
        choices = Choices()
        event = self.quoted_event()
        event.set_extra("_livinghello_fragment_sources", (event,))
        args = {"material_choice": "choose", "material_source": "quoted",
                "use_reference": True, "prompt": "按这个样式拍"}
        self.assertIsNone(choices.resolve(event, args))
        self.assertEqual(event.get_extra(SELECTED).kind, "quoted")

    async def test_cached_baseline_then_tool_history_then_single_vision(self):
        from images.guard_image_cache import ImageObservationCache
        from images.image_history import TOOL_NAME, reference_id
        from main import Main, POLICY_VERSION
        cache = ImageObservationCache()
        self.plugin.engine = SimpleNamespace(vision_label=lambda: "vision", image_cache_ttl=lambda: 300)
        self.plugin._image_observation_cache = lambda: cache
        self.plugin._cached_reference_summary = lambda ev, url: Main._cached_reference_summary(self.plugin, ev, url)
        self.service.describe_reference = AsyncMock(return_value=("识别", "vision_once"))
        url = "https://example.invalid/a.png"
        event = Event("photo", [Image(file=url)])
        cache.store(event.unified_msg_origin, "vision|" + POLICY_VERSION, [{"url": url}],
                    [{"image": 1, "summary": "缓存", "needs_original": False}], "vision", 300)
        self.assertEqual(await self.service.photo_baseline(event, None), ("缓存", "cache"))
        event.unified_msg_origin += "-other"
        self.assertEqual(await self.service.photo_baseline(event, None, allow_vision=False), ("", ""))
        event.unified_msg_origin = Event.unified_msg_origin
        other = url + "?v=2"
        event.components = [Image(file=other)]
        self.assertEqual(await self.service.photo_baseline(event, None, allow_vision=False), ("", ""))
        self.service.attach_receipts(event, SimpleNamespace(conversation=SimpleNamespace(cid="one"),
            contexts=[{"role": "tool", "content": json.dumps({
                "kind": TOOL_NAME, "image_id": reference_id(other), "summary": "历史"})}]))
        self.assertEqual(await self.service.photo_baseline(event, None), ("历史", "history"))
        event.set_extra("_livinghello_history_summaries", {})
        self.service.describe_reference.assert_not_awaited()
        with patch.object(cache, "lookup", side_effect=OSError()):
            self.assertEqual(await self.service.photo_baseline(event, None), ("识别", "vision_once"))
        self.service.describe_reference.assert_awaited_once()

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


class EarlyRecoveryAndCronToolTests(ReceiptRecoveryTests):
    """2027-01-01 两个线上卡点的回归：引用图在请求主模型前找回；定时自拍不再被入口参数拒绝。"""

    def request(self):
        from astrbot.core.agent.message import TextPart
        return SimpleNamespace(
            conversation=SimpleNamespace(cid="cid-1"), contexts=[],
            system_prompt="", extra_user_content_parts=[TextPart(text="换套骚点的衣服宝贝")],
            func_tool=None, image_urls=[])

    def test_attach_receipts_recovers_quoted_image_before_main_model(self):
        from astrbot.core.agent.message import TextPart
        from images.reference_choice import RECOVERED, candidates
        self.save_sent_receipt("req-0240", "-2078270693", self.output)
        event = self.quoted_event(quote_id="-2078270693")
        req = self.request()
        self.service.attach_receipts(event, req)
        self.assertEqual([c.kind for c in candidates(event)], ["quoted"])
        self.assertIsNotNone(event.get_extra(RECOVERED))
        hints = [p.text for p in req.extra_user_content_parts
                 if getattr(p, "text", "").startswith("<!--livinghello:quoted-receipt:v1-->")]
        self.assertEqual(len(hints), 1)
        self.assertIn("原图已经拿到", hints[0])
        self.assertNotIn("生成", hints[0])
        # 再挂一次不重复提示。
        self.service.attach_receipts(event, req)
        self.assertEqual(sum(1 for p in req.extra_user_content_parts
                             if getattr(p, "text", "").startswith("<!--livinghello:quoted-receipt:v1-->")), 1)
        # 主模型按提示选 choose 时能直接选中找回的素材并读出字节。
        args = {"material_choice": "choose", "use_reference": True, "prompt": PROMPT}
        self.service.material_choices = Choices()
        self.assertIsNone(self.service.material_choices.resolve(event, args))
        self.assertEqual(len(self.service.references(event)), 1)

    def test_attach_receipts_does_not_override_real_image(self):
        from images.reference_choice import RECOVERED, candidates
        self.save_sent_receipt("req-0240", "-2078270693", self.output)
        direct = Event(mid="m-direct", components=[Plain(text="换衣服"), Image(file="https://example.invalid/a.png")])
        direct.set_extra("_livinghello_fragment_sources", (direct,))
        req = self.request()
        self.service.attach_receipts(direct, req)
        self.assertIsNone(direct.get_extra(RECOVERED))
        self.assertEqual([c.kind for c in candidates(direct)], ["direct"])

    def cron_tool(self, result):
        from images.guard_image_tool import GenerateImageTool
        self.plugin.execute_deferred_image = AsyncMock(return_value=result)
        event = Event(mid="cron-run")
        event.set_extra("cron_job", {"id": "c03aac6f"})
        self.service.material_choices = Choices()
        return GenerateImageTool(service=self.service), event

    async def test_cron_selfie_with_material_new_still_executes(self):
        tool, event = self.cron_tool({"status": "sent", "revised": "刚睡醒的样子"})
        reply = await tool.call(event, prompt=PROMPT, subject="livinghello", material_choice="new")
        self.plugin.execute_deferred_image.assert_awaited_once()
        self.assertIn("已经拍好并发到当前会话", reply)
        self.assertNotIn("生成", reply)

    async def test_cron_selfie_reports_reason_when_not_sent(self):
        tool, event = self.cron_tool({"status": "failed", "failure": {"kind": "provider_error"}})
        reply = await tool.call(event, prompt=PROMPT, subject="livinghello",
                                material_choice="new", use_reference=True)
        self.plugin.execute_deferred_image.assert_awaited_once()
        self.assertIn("没拍出来", reply)
        self.assertIn("provider_error", reply)
        self.assertIn("send_message_to_user", reply)
        self.assertNotIn("已经拍了", reply.replace("不要说已经拍了", ""))

    async def test_tool_entry_rejection_is_logged(self):
        tool, event = self.cron_tool({"status": "sent"})
        event.set_extra("cron_job", None)
        tool.feedback_only = True
        with self.assertLogs("livinghello-image-offline", level="WARNING") as captured:
            result = await tool.call(event, prompt=PROMPT, subject="livinghello")
        self.assertIn("当前只能记录", result)
        self.assertTrue(any("工具入口未执行" in line for line in captured.output))

    def nested_event(self, inner="-100200300"):
        # 对方引用了自己那条“引用 Bot 照片”的消息：外层引用链里只有内层引用，没有图片组件。
        outer = Reply(id="-1588131958", sender_id="user-one",
                      chain=[Reply(id=inner, sender_id="bot", chain=[]), Plain(text="换套骚点的衣服宝贝")])
        event = Event(mid="m-nested", components=[outer, Plain(text="还没拍给我呢")])
        event.set_extra("_livinghello_fragment_sources", (event,))
        return event

    def test_nested_quote_uses_image_fetched_by_understanding(self):
        from images.reference_choice import QUOTED_IMAGES, RECOVERED, candidates
        event = self.nested_event()
        event.set_extra(QUOTED_IMAGES, [{"url": "https://example.invalid/inner.png",
                                         "message_id": "-100200300"}])
        req = self.request()
        self.service.attach_receipts(event, req)
        self.assertEqual([c.kind for c in candidates(event)], ["quoted"])
        self.assertEqual(candidates(event)[0].message, "-100200300")
        self.assertEqual(candidates(event)[0].image.url, "https://example.invalid/inner.png")
        self.assertIsNotNone(event.get_extra(RECOVERED))

    def test_own_sent_photo_prefers_local_original_over_downloaded_copy(self):
        # 引用的是本插件发过的成图：即使用看图模块回查到了地址，也用本地原图去改图。
        from images.reference_choice import QUOTED_IMAGES, candidates
        self.save_sent_receipt("req-0240", "-100200300", self.output)
        event = self.nested_event()
        event.set_extra(QUOTED_IMAGES, [{"url": "https://example.invalid/compressed.jpg",
                                         "message_id": "-100200300"}])
        self.service.attach_receipts(event, self.request())
        self.assertEqual(candidates(event)[0].image.url, self.output.as_uri())

    def test_upstream_detail_strips_addresses(self):
        from images.guard_image_failure import upstream_detail
        self.assertEqual(upstream_detail({"error": {"message": "bad image, see https://x.y/z?q=1 please"}}),
                         "bad image, see <url> please")
        self.assertEqual(upstream_detail({"data": []}), "-")
        self.assertEqual(upstream_detail({"error": "size not supported"}), "size not supported")

    def test_nested_quote_falls_back_to_sent_receipt(self):
        from images.reference_choice import RECOVERED, candidates
        self.save_sent_receipt("req-0240", "-100200300", self.output)
        event = self.nested_event()
        self.assertEqual(self.service.quoted_message_ids(event), ["-1588131958", "-100200300"])
        self.service.attach_receipts(event, self.request())
        self.assertEqual([c.kind for c in candidates(event)], ["quoted"])
        self.assertEqual(candidates(event)[0].message, "-100200300")
        self.assertEqual(candidates(event)[0].image.url, self.output.as_uri())

    async def test_recovered_quote_normalises_model_material_args(self):
        # 主模型按“改上次成图”选 previous、带来源与序号：引用图已找回时统一按使用引用图执行。
        from images.guard_image_tool import GenerateImageTool
        self.save_sent_receipt("req-0240", "-100200300", self.output)
        event = self.nested_event()
        event.set_extra("_livinghello_fragment_sources", (event,))
        self.plugin._livinghello_detached_enabled = False
        self.service.ensure_tool = lambda: object()
        self.service.values.update(provider_id="native-image", daily_limit=5)
        self.service.attach_receipts(event, self.request())
        self.service.material_choices = Choices()
        self.plugin._stale_reason = lambda e, k: ""
        tool = GenerateImageTool(service=self.service)
        captured = {}

        async def fake_generate(node, prompt, use_reference=False, **_):
            captured["use_reference"] = use_reference
            captured["selected"] = node.get_extra(SELECTED) is not None
            return "照片已经拍好了"

        self.service.generate = fake_generate
        with self.assertLogs("livinghello-image-offline", level="WARNING") as captured_logs:
            reply = await tool.call(event, prompt=PROMPT, subject="previous", material_choice="previous",
                                    material_source="direct", material_number=3)
        self.assertTrue(captured["use_reference"], reply)
        self.assertTrue(captured["selected"], reply)
        self.assertTrue(any("工具调用 args=" in line for line in captured_logs.output))

    def test_sent_photo_is_the_anchor_for_a_quoted_bot_image(self):
        self.save_sent_receipt("req-0313", "-895395056", self.output)
        with self.service._connect() as db:
            payload = json.loads(db.execute(
                "SELECT payload FROM image_receipts WHERE request_id='req-0313'").fetchone()[0])
            payload.update(effective_prompt="浅色地毯上W形坐，白色连裤丝袜，白布幕前。", original_prompt="换个姿势")
            db.execute("UPDATE image_receipts SET payload=? WHERE request_id='req-0313'",
                       (json.dumps(payload, ensure_ascii=False),))
        self.assertIsNone(self.service.sent_photo("-1"))
        self.assertEqual(self.service.photo_description(self.service.sent_photo("-895395056")),
                         "浅色地毯上W形坐，白色连裤丝袜，白布幕前。")
        # 看图模块直接取发图记录里的描述，不回查原图、不看图。
        from input.guard_understanding import Understanding
        self.assertIn("W形坐", Understanding._sent_photo(SimpleNamespace(plugin=self.plugin), "-895395056"))
        self.assertEqual(Understanding._sent_photo(SimpleNamespace(plugin=self.plugin), "-1"), "")

    def test_photo_baseline_prefers_receipt_then_vision(self):
        from images.reference_choice import Candidate, SELECTED
        self.save_sent_receipt("req-0313", "-895395056", self.output)
        with self.service._connect() as db:
            payload = json.loads(db.execute(
                "SELECT payload FROM image_receipts WHERE request_id='req-0313'").fetchone()[0])
            payload.update(effective_prompt="浅色地毯上W形坐，白布幕前。")
            db.execute("UPDATE image_receipts SET payload=? WHERE request_id='req-0313'",
                       (json.dumps(payload, ensure_ascii=False),))
        event = self.quoted_event()
        event.set_extra(SELECTED, Candidate("quoted", "-895395056", 1, object()))
        event.set_extra("_livinghello_understanding", SimpleNamespace(vision_summary="看图得到的描述"))
        # 有发图记录时直接用记录里的描述，不看图。
        self.assertEqual(asyncio.run(self.service.photo_baseline(event, None)),
                         ("浅色地毯上W形坐，白布幕前。", "receipt"))
        # 记录查不到时，用本轮已经看图得到的描述，不重复看图。
        bare = Event(mid="m-bare")
        bare.set_extra("_livinghello_understanding", SimpleNamespace(vision_summary="看图得到的描述"))
        self.assertEqual(asyncio.run(self.service.photo_baseline(bare, None)), ("看图得到的描述", "vision"))

    async def test_unsupported_image_input_redraws_from_photo_record(self):
        from images import guard_image_settings as settings
        from images.guard_image_failure import http_failure
        from images.continuation import KEY
        self.save_sent_receipt("req-0313", "-895395056", self.output)
        with self.service._connect() as db:
            payload = json.loads(db.execute(
                "SELECT payload FROM image_receipts WHERE request_id='req-0313'").fetchone()[0])
            payload.update(effective_prompt="浅色地毯上W形坐，白布幕前。")
            db.execute("UPDATE image_receipts SET payload=? WHERE request_id='req-0313'",
                       (json.dumps(payload, ensure_ascii=False),))
        event = self.quoted_event()
        event.set_extra(KEY, dict(parent_image_id="req-0313", root_image_id="req-0313",
                                  reference_required=False, generation_mode="image_to_image"))
        calls = []

        async def flaky(values, connection, prompt, reference):
            calls.append((prompt, reference))
            if len(calls) == 1:
                raise http_failure(400, json.dumps({"error": {
                    "code": "image_edit_not_supported", "type": "invalid_request_error", "message": "no"}}))
            return (self.output, "")

        self.service._request = flaky
        self.service.renew_reservation = lambda rid: True
        token = settings.IMAGE_EVENT.set(event)
        try:
            result = await self.service._request_with_retry(
                self.service.values, self.service.connection(self.service.values), "换一身黑裙子", (b"\x89PNG\r\n\x1a\n", "image/png"))
        finally:
            settings.IMAGE_EVENT.reset(token)
        self.assertEqual(len(calls), 2)
        second_prompt, second_reference = calls[1]
        self.assertIsNone(second_reference)
        self.assertIn("以原图为基准", second_prompt)
        self.assertIn("W形坐", second_prompt)
        self.assertIn("在此基础上修改", second_prompt)

    async def test_invalid_request_with_downloaded_reference_swaps_to_local_original(self):
        from images import guard_image_settings as settings
        from images.guard_image_failure import http_failure
        local = self.output.read_bytes()
        self.save_sent_receipt("req-0401", "-895395056", self.output)
        event = self.quoted_event()
        calls = []

        async def flaky(values, connection, prompt, reference):
            calls.append((prompt, reference))
            if len(calls) == 1:
                raise http_failure(200, json.dumps({"error": {
                    "type": "invalid_request_error", "message": "bad image"}}))
            return (self.output, "")

        self.service._request = flaky
        self.service.renew_reservation = lambda rid: True
        token = settings.IMAGE_EVENT.set(event)
        try:
            await self.service._request_with_retry(
                self.service.values, self.service.connection(self.service.values), "换一身黑裙子",
                (b"downloaded-jpeg", "image/jpeg"))
        finally:
            settings.IMAGE_EVENT.reset(token)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1][0], local)          # 换回本地原图
        self.assertEqual(calls[1][0], "换一身黑裙子")      # 描述不变
        self.assertEqual(event.get_extra("_livinghello_reference_fallbacks"), 1)
        failure = self.service._image_failure(event, {"prompt": "换一身黑裙子",
                                         "use_reference": True}, "provider_error")
        self.assertFalse(failure["auto_reference_retry"])

    async def test_non_chain_request_uses_its_own_reservation_for_fallback(self):
        # 普通生图（非续集链）的请求预留记录在 _livinghello_chain_reservation 上；
        # 降级重试必须拿到本次请求的预留 ID，不能拿空 ID 让 renew_reservation 永远判假。
        from images import guard_image_settings as settings
        from images.guard_image_failure import http_failure
        self.service.prompt_text = None
        local = self.output.read_bytes()
        self.save_sent_receipt("req-0404", "-895395056", self.output)
        event = self.quoted_event()
        event.set_extra("_livinghello_chain_reservation", "req-0404")
        calls = []

        async def flaky(values, connection, prompt, reference):
            calls.append((prompt, reference))
            if len(calls) == 1:
                raise http_failure(200, json.dumps({"error": {
                    "type": "invalid_request_error", "message": "bad image"}}))
            return (self.output, "")

        self.service._request = flaky
        seen = []

        def renew(rid, **kwargs):
            seen.append(rid)
            return rid == "req-0404"

        self.service.renew_reservation = renew
        token = settings.IMAGE_EVENT.set(event)
        try:
            await self.service._request_with_retry(
                self.service.values, self.service.connection(self.service.values),
                "换一身黑裙子", (b"downloaded-jpeg", "image/jpeg"))
        finally:
            settings.IMAGE_EVENT.reset(token)
        self.assertEqual(seen, ["req-0404"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1][0], local)
        self.assertEqual(calls[1][0], "换一身黑裙子")

    async def test_generate_records_own_reservation_for_non_chain_request(self):
        from images import guard_image_settings as settings
        self.service.prompt_text = None
        self.save_sent_receipt("req-0313", "-895395056", self.output)
        event = self.quoted_event()
        seen = []

        async def request(values, connection, prompt, reference):
            from images.guard_image_settings import IMAGE_EVENT
            seen.append(IMAGE_EVENT.get().get_extra("_livinghello_chain_reservation"))
            return (self.output, "")

        self.service._request = request
        result = await self.service.generate(event, PROMPT, True)
        self.assertIn("照片已经拍好了", result)
        self.assertTrue(seen and all(isinstance(rid, str) and rid for rid in seen))

    async def test_local_original_rejected_falls_back_to_text_redraw(self):
        from images import guard_image_settings as settings
        from images.guard_image_failure import http_failure
        from images.continuation import KEY
        self.save_sent_receipt("req-0402", "-895395056", self.output)
        with self.service._connect() as db:
            payload = json.loads(db.execute(
                "SELECT payload FROM image_receipts WHERE request_id='req-0402'").fetchone()[0])
            payload.update(effective_prompt="浅色地毯上W形坐，白布幕前。")
            db.execute("UPDATE image_receipts SET payload=? WHERE request_id='req-0402'",
                       (json.dumps(payload, ensure_ascii=False),))
        event = self.quoted_event()
        event.set_extra(KEY, dict(parent_image_id="req-0402", root_image_id="req-0402",
                                  reference_required=False, generation_mode="image_to_image"))
        calls = []
        original = (b"\x89PNG\r\n\x1a\n" + b"another-local-file", "image/png")

        async def flaky(values, connection, prompt, reference):
            calls.append((prompt, reference))
            if len(calls) <= 2:
                raise http_failure(200, json.dumps({"error": {
                    "type": "invalid_request_error", "message": "bad image"}}))
            return (self.output, "")

        self.service._request = flaky
        self.service.renew_reservation = lambda rid: True
        token = settings.IMAGE_EVENT.set(event)
        try:
            await self.service._request_with_retry(
                self.service.values, self.service.connection(self.service.values), "换一身黑裙子", original)
        finally:
            settings.IMAGE_EVENT.reset(token)
        self.assertEqual(len(calls), 3)
        self.assertIsNotNone(calls[1][1])                # 第一次仍是本地原图（不重复换）
        self.assertIsNone(calls[2][1])                   # 最后去掉原图
        self.assertIn("以原图为基准", calls[2][0])
        self.assertIn("W形坐", calls[2][0])
        self.assertIn("在此基础上修改", calls[2][0])
        self.assertEqual(calls[1][0], "换一身黑裙子")
        self.assertEqual(event.get_extra("_livinghello_reference_fallbacks"), 2)

    async def test_required_reference_is_not_dropped_and_plain_failure_not_retried(self):
        from images import guard_image_settings as settings
        from images.guard_image_failure import http_failure
        from images.continuation import KEY
        self.save_sent_receipt("req-0403", "-895395056", self.output)
        event = self.quoted_event()
        event.set_extra(KEY, dict(parent_image_id="req-0403", root_image_id="req-0403",
                                  reference_required=True, generation_mode="image_to_image"))
        calls = []

        async def flaky(values, connection, prompt, reference):
            calls.append((prompt, reference))
            raise http_failure(200, json.dumps({"error": {
                "type": "invalid_request_error", "message": "bad request"}}))

        self.service._request = flaky
        self.service.renew_reservation = lambda rid: True
        token = settings.IMAGE_EVENT.set(event)
        try:
            with self.assertRaises(Exception):
                await self.service._request_with_retry(
                    self.service.values, self.service.connection(self.service.values), "换一身黑裙子",
                    (self.output.read_bytes(), "image/png"))
            # 不带原图的请求无效（如密钥、模型名不对）：不重试。
            calls.clear()
            with self.assertRaises(Exception):
                await self.service._request_with_retry(
                    self.service.values, self.service.connection(self.service.values), "画一只猫", None)
        finally:
            settings.IMAGE_EVENT.reset(token)
        self.assertEqual(len(calls), 1)

    def test_nested_quote_without_any_source_stays_unresolved(self):
        from images.reference_choice import RECOVERED, candidates
        event = self.nested_event(inner="-9999")
        self.service.attach_receipts(event, self.request())
        self.assertIsNone(event.get_extra(RECOVERED))
        self.assertEqual(candidates(event), [])

if __name__ == "__main__":
    unittest.main()
