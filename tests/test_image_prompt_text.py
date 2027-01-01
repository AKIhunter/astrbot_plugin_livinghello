"""Offline model routing, migration, and request accounting."""
import asyncio
import gc
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from images.guard_image_prompt import is_prompt_refusal
from images.guard_image_settings import DEFAULTS, ImageSettings
from images.guard_image_text import (LEGACY, MAX_OUTPUT_TOKENS, REQUEST_ATTEMPTS,
                                    FALLBACK_ATTEMPTS, PromptTextUnavailable, _request, _supported)
from reply.guard_native_reply import NativeReplyError


class ProviderOpenAIOfficial:
    def __init__(self, provider_id):
        self.provider_config = {"id": provider_id, "custom_extra_body": {"n": 5, "temperature": 0.5}}
        self.api_keys = ["test-fake", "test-fake-2"]
        self.client = SimpleNamespace(with_options=Mock(return_value=object()))
        self.reply = AsyncMock(return_value=SimpleNamespace(role="assistant", completion_text=provider_id))

    def get_model(self):
        return "model"

    async def text_chat(self, **kwargs):
        return await self.reply(self, **kwargs)


class MultiApiRouterProvider:
    def __init__(self, client, api_type="chat", slot=3):
        self.provider_config = {"id": "router"}
        self.pinned_slot = slot
        self.upstreams = [SimpleNamespace(slot=3, api_type=api_type, client=client)]
        self.max_output_tokens = 120


class PayloadTests(unittest.TestCase):
    def test_recent_history_fits_without_mutating_original(self):
        from images.guard_image_text import _prompt_payload
        data = {"original_prompt": "蓝布上的猫", "attempt_history": [
            {"attempt": i, "prompt": "窗台" * 200} for i in range(111)]}
        before = json.dumps(data)
        payload = _prompt_payload(data, "改写", 2500)
        self.assertLessEqual(len(payload) + 2, 2500)
        view = json.loads(payload)
        self.assertEqual(view["original_prompt"], data["original_prompt"])
        self.assertEqual(view["attempt_history"][-1], data["attempt_history"][-1])
        self.assertGreater(view["omitted_history_entries"], 0)
        self.assertEqual(before, json.dumps(data))

    def test_oversized_target_is_not_silently_truncated(self):
        from images.guard_image_text import _prompt_payload
        with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_input_limit"):
            _prompt_payload({"original_prompt": "猫" * 12000}, "", 50000)


class ImagePromptTextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(gc.collect)
        owner = "astrbot.core.provider.sources.openai_source"
        native = ModuleType(owner)
        native.ProviderOpenAIOfficial = ProviderOpenAIOfficial
        self.enterContext(patch.dict(sys.modules, {owner: native}))
        self.enterContext(patch("images.guard_image_text.RETRY_DELAY_SECONDS", 0))
        self.providers = {key: ProviderOpenAIOfficial(key)
                          for key in ("closing", "general", "fallback", "session")}
        self.event = SimpleNamespace(unified_msg_origin="test:group:room")
        self.profiles = {self.event.unified_msg_origin: self.profile("")}
        self.context = SimpleNamespace(
            get_config=Mock(side_effect=self.profiles.__getitem__),
            get_provider_by_id=Mock(side_effect=self.providers.get),
            get_current_chat_provider_id=AsyncMock(return_value="session"),
            provider_manager=SimpleNamespace(inst_map=self.providers))
        self.plugin = SimpleNamespace(context=self.context, data_dir=Path(directory.name))
        self.health = None
        self.settings = ImageSettings(self.plugin)
        self.old = Mock(return_value={"closing": "closing", "general": "general", "fallback": "fallback",
                                      "daily_limit": 4})
        self.allow = AsyncMock(return_value=True)

    @staticmethod
    def profile(provider_id):
        return {"agent_runner": {"runner_type": "local", "config": {"model": {"provider_id": provider_id}}}}

    def old_config(self):
        self.settings.path.write_text(json.dumps({k: v for k, v in DEFAULTS.items()
                                                   if not k.startswith("prompt_text_")}))
        self.settings = ImageSettings(self.plugin)

    async def complete(self, key):
        return await self.settings.prompt_text.complete(
            self.event, key, "output prompt", {"description": "窗边的猫"},
            authorize=self.allow, read_legacy=self.old)

    async def test_legacy_order_migrated_without_cap(self):
        self.old_config()
        self.assertEqual(self.settings.values["prompt_text_provider_id"], LEGACY)
        self.assertTrue(self.settings.read()["prompt_text_usage"]["migration_pending"])
        self.old.assert_not_called()
        self.assertEqual(await self.complete("first"), "closing")
        self.old.return_value = {"closing": "session", "daily_limit": 1}
        self.settings = ImageSettings(self.plugin)
        self.assertEqual(await self.complete("first"), "closing")  # persistent replay
        self.assertEqual(await self.complete("second"), "closing")
        self.providers["closing"].provider_config["enable"] = False
        self.assertEqual(await self.complete("third"), "general")
        self.providers["general"].provider_config["enable"] = False
        self.assertEqual(await self.complete("fourth"), "fallback")
        self.old.assert_called_once()
        self.context.get_current_chat_provider_id.assert_not_awaited()
        self.assertNotIn("limit", self.settings.read()["prompt_text_usage"])
        self.assertEqual(await self.complete("fifth"), "fallback")
        self.assertEqual(self.settings.used(), 0)

    async def test_legacy_zero_and_above_fifty(self):
        self.settings.path.write_text(json.dumps(dict(DEFAULTS, prompt_text_daily_limit=0)), encoding="utf8")
        self.settings = ImageSettings(self.plugin)
        self.assertNotIn("prompt_text_daily_limit", self.settings.values)
        for i in range(52):
            self.assertEqual(await self.complete(str(i)), "session")
        self.assertEqual(await self.complete("51"), "session")
        self.assertEqual(self.settings.prompt_text.usage()["used"], 52)
        self.assertEqual(self.providers["session"].reply.await_count, 52)
        self.assertEqual(self.settings.used(), 0)

    async def test_legacy_empty_models_still_use_session_then_migrated_fallback(self):
        self.old_config()
        self.profiles[self.event.unified_msg_origin] = self.profile("general")
        self.old.return_value = {"closing": "", "general": "", "fallback": "fallback", "daily_limit": 6}
        self.assertEqual(await self.complete("first"), "session")
        self.context.get_current_chat_provider_id.return_value = "missing"
        self.assertEqual(await self.complete("second"), "fallback")
        self.assertEqual(self.context.get_current_chat_provider_id.await_count, 2)
        self.context.get_config.assert_not_called()

    async def test_blank_selector_uses_each_target_profile_before_session_override(self):
        first = self.event.unified_msg_origin
        second = "test:friend:user"
        self.profiles.update({first: self.profile("general"), second: self.profile("closing")})
        self.assertEqual(await self.complete("first"), "general")
        self.event.unified_msg_origin = second
        self.assertEqual(await self.complete("second"), "closing")
        self.context.get_current_chat_provider_id.assert_not_awaited()

        self.profiles[second] = self.profile("")
        self.assertEqual(await self.complete("third"), "session")
        self.context.get_current_chat_provider_id.assert_awaited_once_with(second)
        self.profiles[second] = {"agent_runner": {"runner_type": "dify", "config": {}}}
        self.assertEqual(await self.complete("fourth"), "session")

    async def test_explicit_model_ignores_native_profile_and_session(self):
        self.profiles[self.event.unified_msg_origin] = self.profile("general")
        self.settings.values["prompt_text_provider_id"] = "closing"
        self.assertEqual(await self.complete("first"), "closing")
        self.settings.values["prompt_text_provider_id"] = "missing"
        with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_model_unavailable"):
            await self.complete("second")
        self.context.get_config.assert_not_called()
        self.context.get_current_chat_provider_id.assert_not_awaited()
        self.assertEqual(self.settings.prompt_text.usage()["used"], 1)

    async def test_unavailable_main_model_does_not_use_session_or_claim_quota(self):
        route = self.event.unified_msg_origin
        self.providers["general"].provider_config["enable"] = False
        self.providers["closing"].provider_config["api_type"] = "image_generation"
        for provider_id in ("missing", "general", "closing"):
            with self.subTest(provider=provider_id):
                self.profiles[route] = self.profile(provider_id)
                with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_model_unavailable"):
                    await self.complete("same-slot")
        with patch.object(self.context, "get_config", side_effect=RuntimeError("profile read failed")):
            with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_model_unavailable"):
                await self.complete("same-slot")
        self.context.get_current_chat_provider_id.assert_not_awaited()
        self.providers["session"].reply.assert_not_awaited()
        self.assertEqual(self.settings.prompt_text.usage()["used"], 0)

        self.profiles[route] = self.profile("")
        self.assertEqual(await self.complete("same-slot"), "session")

    async def test_choosing_pinned_chat_limits_wire_options_without_touching_live_provider(self):
        pinned = MultiApiRouterProvider(self.providers["session"])
        self.providers["router:upstream_3"] = pinned
        self.providers["router"] = MultiApiRouterProvider(self.providers["session"], slot=0)
        self.providers["image-only"] = MultiApiRouterProvider(self.providers["fallback"], api_type="image_generation")
        available = {target["id"] for target in self.settings.read()["prompt_text_providers"]}
        self.assertIn("router:upstream_3", available)
        self.assertFalse({"router", "image-only"} & available)
        await self.settings.save({"expected_revision": self.settings.read()["revision"],
                                  "values": {"prompt_text_provider_id": "router:upstream_3"}})
        self.assertEqual(await self.complete("first"), "session")
        self.old.assert_not_called()
        live = self.providers["session"]
        args, kwargs = live.reply.await_args
        self.assertEqual(kwargs["request_max_retries"], 1)
        self.assertEqual(kwargs["contexts"], [])
        self.assertIsNone(kwargs["func_tool"])
        self.assertEqual(live.provider_config["custom_extra_body"], {"n": 5, "temperature": 0.5})
        self.assertEqual(args[0].provider_config["custom_extra_body"], {"n": 1, "temperature": 0.5, "max_tokens": 120})
        self.assertEqual(len(args[0].api_keys), 1)
        self.assertEqual(len(live.api_keys), 2)
        live.client.with_options.assert_called_once_with(max_retries=0, timeout=30)
        pinned.max_input_chars = 10
        with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_input_limit"):
            await self.complete("too-long")
        pinned.max_input_chars = 1000
        self.assertEqual(self.settings.prompt_text.usage()["used"], 1)
        for value in (True, -1, 1001, 1.5):
            with self.assertRaises(NativeReplyError):
                await self.settings.save({"expected_revision": self.settings.read()["revision"],
                                          "values": {"prompt_text_daily_limit": value}})
        self.assertEqual(await self.complete("second"), "session")
        self.assertEqual(await self.complete("first"), "session")

    def test_default_output_budget_fits_reasoning_tokens(self):
        # 推理模型的思考 token 也占 max_tokens；500 会把改词正文截断成空/残句。
        # 按运维要求放开到路由代码允许的硬天花板 131072，避免思考阶段提前截断。
        self.assertEqual(MAX_OUTPUT_TOKENS, 131072)
        self.assertLessEqual(MAX_OUTPUT_TOKENS, 131072)
        binding = _supported(self.providers["closing"])
        self.assertIsNotNone(binding)
        self.assertEqual(binding[1], MAX_OUTPUT_TOKENS)
        requested = _request(binding)
        self.assertEqual(requested.provider_config["custom_extra_body"]["max_tokens"],
                         MAX_OUTPUT_TOKENS)

    async def test_standalone_draft_carries_effective_node_prompt_once_and_has_no_fallback(self):
        pinned = MultiApiRouterProvider(self.providers["session"], slot=0)
        pinned.router_mode = "standalone"
        pinned.upstreams[0].system_prompt = "离线节点提示：NO-RAW-OUTPUT"
        self.providers["router:api_upstream_3"] = pinned
        self.settings.values["prompt_text_provider_id"] = "router:api_upstream_3"
        self.assertEqual(await self.complete("standalone"), "session")
        live = self.providers["session"]
        wire = live.reply.await_args.kwargs
        self.assertEqual(wire["system_prompt"].count("离线节点提示：NO-RAW-OUTPUT"), 1)
        self.assertTrue(wire["system_prompt"].endswith("\n\n离线节点提示：NO-RAW-OUTPUT"))
        self.assertIsNone(wire["func_tool"])
        pinned.upstreams[0].system_prompt = "汉" * 11000
        with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_input_limit"):
            await self.complete("standalone-over-budget")
        live.reply.assert_awaited_once()
        self.assertEqual(self.settings.prompt_text.usage()["used"], 1)

    async def test_transport_failure_keeps_stable_code_but_logs_real_cause(self):
        self.providers["session"].reply.side_effect = RuntimeError("upstream boom detail")
        with self.assertLogs("LivingHello.image_text", level="WARNING") as logs:
            with self.assertRaises(PromptTextUnavailable) as ctx:
                await self.complete("transport-boom")
        # Callers match the code exactly; detail must not leak into the reason string.
        self.assertEqual(str(ctx.exception), "prompt_text_result_unknown")
        self.assertTrue(any("upstream boom detail" in line for line in logs.output), logs.output)

    async def test_truncated_empty_completion_logs_finish_reason(self):
        self.providers["session"].reply = AsyncMock(return_value=SimpleNamespace(
            role="assistant", completion_text="   ",
            raw_completion={"choices": [{"finish_reason": "length"}]},
            usage=SimpleNamespace(completion_tokens=500)))
        with self.assertLogs("LivingHello.image_text", level="WARNING") as logs:
            with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_result_unknown"):
                await self.complete("truncated-empty")
        joined = "\n".join(logs.output)
        self.assertIn("finish_reason=length", joined)

    async def test_nonempty_length_truncated_draft_is_rejected_and_not_saved(self):
        self.providers["session"].reply = AsyncMock(return_value=SimpleNamespace(
            role="assistant", completion_text="全身构图，黑色丝袜，脚底正对镜头，",
            raw_completion={"choices": [{"finish_reason": "length"}]},
            usage=SimpleNamespace(completion_tokens=8192)))
        with self.assertLogs("LivingHello.image_text", level="WARNING") as logs:
            with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_result_unknown"):
                await self.complete("truncated-nonempty")
        self.assertIn("finish_reason=length", "\n".join(logs.output))
        # 残稿不作为成功答案保存，也不计入使用次数。
        import sqlite3
        with sqlite3.connect(self.settings.ledger) as db:
            row = db.execute(
                "SELECT answer FROM prompt_text_calls WHERE request_id=?",
                ("truncated-nonempty",)).fetchone()
        self.assertIsNone(row)
        self.assertEqual(self.settings.prompt_text.usage()["used"], 0)
        # 模型恢复后，同一个 key 可以重新请求并成功计一次使用。
        self.providers["session"].reply = AsyncMock(return_value=SimpleNamespace(
            role="assistant", completion_text="完整稿",
            raw_completion={"choices": [{"finish_reason": "stop"}]}))
        self.assertEqual(await self.complete("truncated-nonempty"), "完整稿")
        self.assertEqual(self.providers["session"].reply.await_count, 1)
        self.assertEqual(self.settings.prompt_text.usage()["used"], 1)

    async def test_timeout_and_simultaneous_call_do_not_duplicate_or_reset_quota(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def timeout(*args, **kwargs):
            calls.append(1)
            started.set()
            await release.wait()
            raise TimeoutError()

        self.providers["session"].reply.side_effect = timeout
        work = asyncio.create_task(self.complete("first"))
        await started.wait()
        # 同一个 key 并发第二次调用不重复发请求。
        with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_result_unknown"):
            await self.complete("first")
        release.set()
        with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_result_unknown"):
            await work
        # 一次 complete 内按上限重试；超时失败不计入使用次数也不留下占用。
        self.assertEqual(len(calls), REQUEST_ATTEMPTS)
        self.settings = ImageSettings(self.plugin)
        self.assertEqual(self.settings.prompt_text.usage()["used"], 0)
        self.providers["session"].reply = AsyncMock(return_value=SimpleNamespace(
            role="assistant", completion_text="ok"))
        self.assertEqual(await self.complete("first"), "ok")
        self.assertEqual(self.settings.prompt_text.usage()["used"], 1)

    async def test_transient_failure_retries_then_succeeds_and_counts_once(self):
        self.providers["session"].reply = AsyncMock(side_effect=[
            RuntimeError("transient 503"), RuntimeError("transient 503"),
            SimpleNamespace(role="assistant", completion_text="窗边的猫")])
        self.assertEqual(await self.complete("transient-ok"), "窗边的猫")
        self.assertEqual(self.providers["session"].reply.await_count, 3)
        self.assertEqual(self.settings.prompt_text.usage()["used"], 1)

    async def test_primary_failure_falls_back_to_main_model_and_probe_alerts(self):
        self.health = SimpleNamespace(model_fault=AsyncMock())
        self.plugin._reply_health = lambda: self.health
        self.settings = ImageSettings(self.plugin)
        self.profiles[self.event.unified_msg_origin] = self.profile("general")
        self.settings.values["prompt_text_provider_id"] = "closing"
        self.providers["closing"].reply = AsyncMock(side_effect=RuntimeError("upstream 401 boom"))
        self.providers["general"].reply = AsyncMock(return_value=SimpleNamespace(
            role="assistant", completion_text="主模型改写稿"))
        with patch("images.guard_image_text.PROBE_DELAY_SECONDS", 0), \
             patch("images.guard_image_text.PROBE_INTERVAL_SECONDS", 3600):
            self.assertEqual(await self.complete("degraded"), "主模型改写稿")
            self.assertEqual(self.providers["closing"].reply.await_count, REQUEST_ATTEMPTS)
            self.assertEqual(self.providers["general"].reply.await_count, 1)
            self.assertEqual(self.settings.prompt_text.usage()["used"], 1)
            self.assertTrue(self.settings.prompt_text.degraded)
            # 后台探测：配置的提示词模型仍异常 → 告警指出具体配置项。
            await asyncio.sleep(0.05)
            self.health.model_fault.assert_awaited()
            args, kwargs = self.health.model_fault.await_args
            self.assertEqual(args[0], "prompt_text")
            self.assertEqual(kwargs["provider_id"], "closing")
            self.assertEqual(kwargs["model"], "model")
            self.assertIn("prompt_text_provider_id", kwargs["detail"])
            # 配置的提示词模型恢复后，探测清除降级状态。
            self.providers["closing"].reply = AsyncMock(return_value=SimpleNamespace(
                role="assistant", completion_text="ok"))
            healthy, info = await self.settings.prompt_text.probe_primary()
            self.assertTrue(healthy)
            self.assertEqual(info, {})
            self.assertFalse(self.settings.prompt_text.degraded)
        await self.settings.close()

    async def test_primary_and_fallback_both_fail_no_usage_and_key_can_retry(self):
        self.profiles[self.event.unified_msg_origin] = self.profile("general")
        self.settings.values["prompt_text_provider_id"] = "closing"
        self.providers["closing"].reply = AsyncMock(side_effect=RuntimeError("down"))
        self.providers["general"].reply = AsyncMock(side_effect=RuntimeError("main down too"))
        with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_result_unknown"):
            await self.complete("both-down")
        self.assertEqual(self.providers["closing"].reply.await_count, REQUEST_ATTEMPTS)
        self.assertEqual(self.providers["general"].reply.await_count, FALLBACK_ATTEMPTS)
        self.assertEqual(self.settings.prompt_text.usage()["used"], 0)
        # 失败不留下占用：同一个 key 下次仍可重试并成功。
        self.providers["closing"].reply = AsyncMock(return_value=SimpleNamespace(
            role="assistant", completion_text="恢复稿"))
        self.assertEqual(await self.complete("both-down"), "恢复稿")
        self.assertEqual(self.settings.prompt_text.usage()["used"], 1)

    async def test_authorization_lost_before_reservation_does_not_charge(self):
        self.allow.return_value = False
        with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_authorization_changed"):
            await self.complete("first")
        self.assertEqual(self.settings.prompt_text.usage()["used"], 0)
        self.providers["session"].reply.assert_not_awaited()


class NativeImagePromptTextTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_wire_retries_upstream_500_then_succeeds(self):
        try:
            from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial as Native
            import httpx
        except ImportError:
            self.skipTest("需要 AstrBot OpenAI Chat Completions 适配器")

        requests = []

        def intercept(req):
            body = json.loads(req.content)
            requests.append(body)
            user_text = body["messages"][-1]["content"]
            if "终将失败" in user_text:
                return httpx.Response(500, json={"error": {"message": "offline failure"}})
            if "先失败" in user_text and len(requests) == 1:
                return httpx.Response(500, json={"error": {"message": "offline failure"}})
            return httpx.Response(200, json={
                "id": "offline", "object": "chat.completion", "created": 1, "model": "model",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "窗边的猫"}}],
            })

        http = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(intercept)))
        with patch.object(Native, "_create_http_client", return_value=http):
            live = Native({"id": "native", "key": ["fixture-only"], "model": "model",
                           "api_base": "https://offline.invalid/v1",
                           "custom_extra_body": {"n": 5, "max_tokens": 5000, "messages": []}}, {})
        context = SimpleNamespace(get_provider_by_id=lambda _: live)
        with TemporaryDirectory() as directory:
            settings = ImageSettings(SimpleNamespace(context=context, data_dir=Path(directory)))
            settings.values["prompt_text_provider_id"] = "native"
            event = SimpleNamespace(unified_msg_origin="test:group:room")
            allow = AsyncMock(return_value=True)

            async def complete(key, description):
                return await settings.prompt_text.complete(
                    event, key, "output prompt", {"description": description},
                    authorize=allow, read_legacy=None)

            self.assertEqual(await complete("success", "先失败后成功"), "窗边的猫")
            self.assertEqual(len(requests), 2)
            self.assertEqual(settings.prompt_text.usage()["used"], 1)
            with self.assertRaisesRegex(PromptTextUnavailable, "prompt_text_result_unknown"):
                await complete("failed", "终将失败")
            self.assertEqual(len(requests), 2 + REQUEST_ATTEMPTS)
            self.assertEqual(settings.prompt_text.usage()["used"], 1)
            for body in requests:
                self.assertEqual((body["max_tokens"], body["n"], body["stream"]),
                                 (MAX_OUTPUT_TOKENS, 1, False))
                self.assertEqual([message["role"] for message in body["messages"]], ["system", "user"])
                self.assertNotIn("tools", body)


class PromptRefusalDetectorTests(unittest.TestCase):
    REFUSALS = (
        "抱歉，我不能按这个要求写画面描述，因为其中包含性暗示和情趣化的表达。",
        "对不起，我无法为你生成包含露骨内容的图片。",
        "我不能帮你写这段描述。",
        "作为一个AI语言模型，我不能提供这类内容。",
        "I'm sorry, but I can't help with that request.",
        "I cannot generate sexually explicit descriptions.",
    )
    PROMPTS = (
        "画面采用全身构图，从头顶到双脚完整入画，穿黑色丝袜，衣物贴合身形但保留遮挡。",
        "镜头略低角度，手不能遮挡面部，脚底正对镜头成为视觉焦点。",
        "构图不能裁切脚部，双脚都要完整入画，黑色薄透丝袜。",
        "她没有遮挡面部，黑色蕾丝吊带短裙，暖光卧室，平视全身。",
        "画面描述：人物仰躺，一条腿屈膝抬起，脚底朝向镜头，黑色丝袜包裹脚掌。",
    )

    def test_refusals_detected(self):
        for text in self.REFUSALS:
            with self.subTest(text=text):
                self.assertTrue(is_prompt_refusal(text))

    def test_real_visual_prompts_not_flagged(self):
        for text in self.PROMPTS:
            with self.subTest(text=text):
                self.assertFalse(is_prompt_refusal(text))
