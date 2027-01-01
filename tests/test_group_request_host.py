"""4.30.5 host method regressions, NOT a booted-host/platform end-to-end test.

AST executes the real admission, native session, request/persona and builder code.
DB/writer, registries, media, runner and presentation are in-process doubles;
no provider, credential, installation or network access is required.
"""
import ast
import asyncio
import copy
import dataclasses
import enum
import importlib.util
import logging
import os
from pathlib import Path
import sys
from contextlib import nullcontext
from functools import partial
from types import ModuleType, SimpleNamespace as NS
from typing import Generic, TypeVar
import unittest
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.message_components import At, Image, Plain, Record, Reply
from gate.guard_message_policy import MessagePolicy
from host_fixtures import compile_classes

ROOT = Path(__file__).resolve().parents[1]
SOURCE = os.environ.get("ASTRBOT_GROUP_SOURCE") or os.environ.get("ASTRBOT_NATIVE_SOURCE")


def extract(root, relative, names, namespace, methods=None):
    """Compile unchanged selected host bodies, omitting startup imports only."""
    path = root / relative
    nodes = [n for n in ast.parse(path.read_text(encoding="utf-8")).body
             if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name in names]
    if {n.name for n in nodes} != set(names):
        raise AssertionError(f"Host interface changed: {relative}: {names}")
    for node in nodes:
        if methods and node.name in methods:
            node.body = [n for n in node.body if getattr(n, "name", None) in methods[node.name]]
            if {n.name for n in node.body} != set(methods[node.name]):
                raise AssertionError(f"Host methods changed: {relative}")
        if node.name == "Main":
            namespace["registrations"] = {n.name: [ast.unparse(d) for d in n.decorator_list] for n in node.body}
            for method in node.body:
                method.decorator_list = []  # Inspect registrations, never mutate host registries.
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])),
                 str(path), "exec"), namespace)


class Request:
    def __init__(self, prompt="", **kwargs):
        self.__dict__.update(prompt=prompt, conversation=None, contexts=[], image_urls=[],
                             audio_urls=[], extra_user_content_parts=[], system_prompt="",
                             func_tool=None, session_id=None, model=None)
        self.__dict__.update(kwargs)


class Event:
    unified_msg_origin = "adapter:GroupMessage:1001"
    def __init__(self, text="question", components=None):
        self.message_str, self.extra, self.stopped = text, {}, False
        self.message_obj = NS(message=components if components is not None else [Plain(text)])
        self.role, self.is_wake, self.is_at_or_wake_command = "admin", True, True
        self.platform_meta = NS(support_proactive_message=False, support_streaming_message=False)
        self.send, self.send_typing, self.stop_typing = AsyncMock(), AsyncMock(), AsyncMock()
        self.results = []
    def get_extra(self, key): return self.extra.get(key)
    def set_extra(self, key, value): self.extra[key] = value
    def request_llm(self, *, prompt): return Request(prompt)
    def get_group_id(self): return "1001"
    def get_sender_id(self): return "123"
    def get_platform_name(self): return "aiocqhttp"
    def get_platform_id(self): return "adapter"
    def is_stopped(self): return self.stopped
    def stop_event(self): self.stopped = True
    def set_result(self, result): self.results.append(result)
    def clear_result(self): pass


class MemoryManager:
    """Yielding storage makes the old private-lock/native-opening race observable."""
    def __init__(self):
        self.current, self.rows, self.created, self.writers = None, {}, [], []
        self.db = NS(conversation_store=self)
    async def get_curr_conversation_id(self, _umo):
        observed = self.current
        await asyncio.sleep(0)
        return observed
    async def new_conversation(self, umo, *, platform_id):
        cid = f"cid-{len(self.created) + 1}"
        self.created.append(cid)
        await asyncio.sleep(0)
        self.rows[cid] = NS(cid=cid, umo=umo, content=[], revision=0)
        self.current = cid
        return cid
    async def get_metadata(self, cid): return self.rows.get(cid)
    async def read_for_execution(self, cid):
        row = copy.deepcopy(self.rows[cid])
        return row, NS(cid=cid, revision=row.revision)
    def to_legacy_conversation(self, row):
        return NS(cid=row.cid, user_id=row.umo, revision=row.revision)
    async def create_event_writer(self, cid, **kwargs):
        def commit(messages):
            self.rows[cid].content = copy.deepcopy([m for m in messages if m["role"] != "system"])
            self.rows[cid].revision += 1
        writer = NS(cid=cid, commit=commit, **kwargs)
        self.writers.append(writer)
        return writer


@unittest.skipUnless(SOURCE and (Path(SOURCE) / "core/agent_input.py").is_file(),
                     "Set ASTRBOT_GROUP_SOURCE (or ASTRBOT_NATIVE_SOURCE) to local host source")
class GroupRequestHostTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        modules_patch = patch.dict(sys.modules)
        self.addCleanup(modules_patch.stop)
        modules_patch.start()
        native = ModuleType("_livinghello_group_host_fixture")
        sys.modules[native.__name__] = native
        ns = self.ns = native.__dict__
        ns.update(dataclass=dataclasses.dataclass, field=dataclasses.field, Enum=enum.Enum,
                  asyncio=asyncio, copy=copy, logger=logging.getLogger(__name__))
        # Reuse the repository's offline class compiler, with this test's source selector.
        with patch("host_fixtures.source", return_value=Path(SOURCE)):
            compile_classes("core/agent/runtime.py", {"AgentRole", "AgentPermissions", "AgentInput"}, ns)
        def module(name, **values):
            result = ModuleType(name)
            result.__dict__.update(values)
            sys.modules[name] = result
            return result
        async def noop(*_args, **_kwargs): return None
        class ToolSet:
            def __init__(self, tools=()): self.tools = list(tools)
        class Portable:
            @classmethod
            def model_construct(cls, **kwargs): return NS(**kwargs)
        self.manager = MemoryManager()
        self.personas = AsyncMock(return_value=("persona", {"prompt": "PERSONA-ONCE"}, False))
        self.config = {"agent": {"runtime": "astrbot"}, "provider_settings": {"wake_prefix": ""}}
        self.context = NS(conversation_manager=self.manager, get_config=lambda **_: self.config,
                          persona_manager=NS(resolve_selected_persona=self.personas, personas_v3=[]),
                          get_llm_tool_manager=lambda: NS(get_registered_tools=lambda: []))
        policy = MessagePolicy({"message_blacklist_qq": ["999"]})
        ns.update(Star=object)
        hooks = {"_request_group_llm", "_group_requests", "bind_group_request_to_core", "restore_group_request_input"}
        extract(ROOT, "main.py", {"Main"}, ns, {"Main": hooks})
        self.plugin = ns["Main"]()
        self.plugin.context = self.context
        self.plugin._policy = lambda: policy
        self.plugin._policy_send_reason = lambda _: ""
        self.plugin._event_policy = lambda _: {"read_allowed": True}
        self.group = self.plugin._group_requests()
        self.addCleanup(self.group.close)
        self.waiting, self.request_hooks, self.built, self.inputs = [], [], [], []
        async def call_hook(event, kind, *args, **_kwargs):
            if kind == "waiting":
                self.waiting.append(event)
                await self.plugin.bind_group_request_to_core(event)
            else:
                await self.plugin.restore_group_request_input(event, args[0])
                self.request_hooks.append((event.message_str, event.message_obj.message, args[0]))
            return event.is_stopped()
        module("astrbot.core.pipeline.context_utils", call_event_hook=call_hook)
        module("astrbot.core.star.star_handler", EventType=NS(OnWaitingLLMRequestEvent="waiting", OnLLMRequestEvent="request"))
        module("astrbot.core.agent.runtime", AgentInput=ns["AgentInput"], AgentPermissions=ns["AgentPermissions"])
        module("astrbot.core.agent.input", PlainInput=Portable)
        module("astrbot.core.provider.entities", ProviderRequest=Request)
        media = module("astrbot.core.agent_media", get_quoted_message_settings=lambda _: {}, append_quoted_content=noop)
        media_patch = patch("astrbot.core.agent_media", media, create=True)
        self.addCleanup(media_patch.stop)
        media_patch.start()
        self.media = media
        provider = NS(provider_config={})
        providers = module("astrbot.core.provider.capabilities", supports_modality=lambda *_: False)
        providers.select_chat_provider = AsyncMock(return_value=provider)
        providers.resolve_fallback_providers = lambda *_: []
        providers.select_image_provider = lambda provider, *_: provider
        module("astrbot.core.provider", capabilities=providers)
        ns.update(AgentWakeupEvent=type("Wakeup", (), {}), ProviderRequest=Request, File=type("File", (), {}),
                  Video=type("Video", (), {}), Image=Image, Record=Record, Reply=Reply, TextPart=type("TextPart", (), {}),
                  normalize_and_dedupe_strings=lambda rows: list(dict.fromkeys(rows)),
                  normalize_model_image_max_size=lambda _: 1024, IMAGE_COMPRESS_DEFAULT_MAX_SIZE=1024, prepare_request_images=noop,
                  supplement_mention_display=lambda *_args, **_kwargs: None)
        extract(Path(SOURCE), "core/agent_input.py", {"CollectedInput", "PreparedRequest", "matches_provider_wake_prefix",
                "prepare_agent_input", "admit_agent_input", "prepare_input_content", "apply_prompt_prefix", "append_system_reminders"}, ns)
        ns["collect_plugin_capabilities"] = lambda *_: (ToolSet(), [])
        extract(Path(SOURCE), "core/astr_agent_runtime/main_agent/request.py", {"collect_initial_request", "prepare_request"}, ns)
        ns.update(apply_skills=noop, ToolSet=ToolSet, resolve_tools=lambda _, tools: tools,
                  set_persona_custom_error_message_on_event=lambda *_: None,
                  extract_persona_custom_error_message_from_persona=lambda _: None)
        extract(Path(SOURCE), "core/astr_agent_runtime/main_agent/persona.py", {"apply_persona"}, ns)
        ns.update(request=NS(prepare_request=ns["prepare_request"]), providers=providers,
                  persona=NS(apply_persona=ns["apply_persona"]), workspace=NS(apply_workspace_instructions=noop),
                  knowledge_base=NS(apply_knowledge_base=noop), computer_use=NS(apply_computer_use=noop),
                  web_search=NS(apply_web_search=lambda *_: ""), plugins=NS(filter_tools=lambda _, tools: tools),
                  subagent=NS(apply_subagents=AsyncMock(return_value=True)), AstrAgentContext=lambda **kw: NS(**kw),
                  MessageType=NS(GROUP_MESSAGE="group"), ConversationManager=MemoryManager,
                  call_event_hook=call_hook, EventType=NS(OnLLMRequestEvent="request"),
                  ConversationHistoryObserver=lambda *_: None, decoded_blocked=[], LLM_ERROR_MESSAGE_EXTRA_KEY="llm_error")
        Event.get_message_type = lambda _: "group"
        async def runner(_context, _provider, req, _config, agent_context, **_kwargs):
            messages = ([{"role": "system", "content": req.system_prompt}] + copy.deepcopy(req.contexts)
                        + [{"role": "user", "content": req.prompt}])
            return NS(req=req, run_context=NS(messages=messages, context=agent_context, run_end_reason="completed"),
                      request_context_manager=NS(process=AsyncMock(side_effect=lambda rows: rows)),
                      _sanitize_contexts_for_provider=copy.deepcopy, request_stop=Mock())
        module("astrbot.core.astr_agent_runtime.execution", create_native_runner=runner)
        extract(Path(SOURCE), "core/astr_agent_runtime/main_agent/builder.py", {"MainAgentBuildResult", "build_main_agent"}, ns)
        module("astrbot.core.astr_agent_runtime.main_agent.builder", build_main_agent=ns["build_main_agent"])
        self.build_config = NS(provider_settings={}, provider_wake_prefix="", file_extract_enabled=False, timezone=None,
                               enable_message_delivery=False, llm_safety_mode=False, add_cron_tools=False,
                               group_message_history_enabled=False, tool_schema_mode="native", fallback_provider_ids=[],
                               validate_provider_endpoint=False, call_request_hook=True,
                               max_quoted_fallback_images=3)
        fixture = self
        class Session:
            def __init__(self, runtime, cid, umo): self.runtime, self.id, self.umo, self.closed = runtime, cid, umo, False
            async def run_turn(self, input, **_kwargs):
                built = await self._prepare_turn(NS(input=input), fixture.build_config)
                fixture.assertIsNotNone(built)
                fixture.built.append(built)
                fixture.inputs.append(input)
                return NS(done=True, request_stop=lambda: None, result=AsyncMock(return_value=NS(status="completed")))
        ns.update(NativeAgentSession=Session, FileInput=type("FileInput", (), {}), ImageInput=type("ImageInput", (), {}),
                  format_input_content=lambda parts: "".join(part.text for part in parts))
        extract(Path(SOURCE), "core/astr_agent_runtime/main_session.py", {"MainAgentInput", "MainAgentSession"}, ns,
                {"MainAgentSession": {"_prepare_turn"}})
        ns.update(AgentRuntime=object)
        extract(Path(SOURCE), "core/astr_agent_runtime/runtime.py", {"AstrAgentRuntime"}, ns,
                {"AstrAgentRuntime": {"__init__", "open_session"}})
        self.runtime = ns["AstrAgentRuntime"](self.context, agent_configs=None,
                         subagents=NS(store=NS(find_native_conversation=lambda *_: None)))
        async def present(*_args, **_kwargs): yield NS(chain=[Plain("answer")], type="plain")
        ns.update(Stage=object, partial=partial, deepcopy=copy.deepcopy, try_capture_follow_up=lambda *_: None,
                  present_turn=present, MessageEventResult=NS, ResultContentType=NS(LLM_RESULT="llm"),
                  TurnStatus=NS(CANCELLED="cancelled", FAILED="failed"), plugin_scope=lambda *_: nullcontext(),
                  active_event_registry=NS(register_agent_stop_callback=lambda *_: None, unregister_agent_stop_callback=lambda *_: None))
        extract(Path(SOURCE), "core/pipeline/process_stage/method/agent_sub_stages/internal.py", {"InternalAgentSubStage"}, ns,
                {"InternalAgentSubStage": {"process"}})
        self.runtime.active_turn = lambda _: None

    async def prepare(self, event):
        input = await self.ns["prepare_agent_input"](self.context, event,
                        provider_wake_prefix=self.build_config.provider_wake_prefix)
        self.assertIsNotNone(input)
        session = await self.runtime.open_session(event.unified_msg_origin, input=input)
        return await session._prepare_turn(NS(input=input), self.build_config)

    async def request(self, event, prompt="plugin prompt"):
        req = await self.plugin._request_group_llm(event, prompt)
        event.set_extra("provider_request", req)  # Core's handler-yield boundary.
        return req

    def install_native_quote_assembler(self):
        source = Path(SOURCE) / "core/agent_media.py"
        if not source.is_file():
            self.skipTest("宿主快照缺少 core/agent_media.py")
        from astrbot.api.message_components import Reply as MessageReply

        class TextPart:
            def __init__(self, text):
                self.text = text

        async def extract_quoted_message_text(_event, quote, *, settings):
            return quote.message_str

        namespace = {
            "Reply": MessageReply,
            "TextPart": TextPart,
            "extract_quoted_message_text": extract_quoted_message_text,
            "DEFAULT_QUOTED_MESSAGE_SETTINGS": object(),
            "logger": logging.getLogger("livinghello-native-quote-test"),
        }
        extract(Path(SOURCE), "core/agent_media.py", {"append_quoted_content"}, namespace)
        self.media.append_quoted_content = namespace["append_quoted_content"]

        async def no_quoted_images(*_args, **_kwargs):
            return []
        self.ns["extract_quoted_message_images"] = no_quoted_images

    async def test_waiting_and_native_first_open_share_host_lock_not_private_lock(self):
        own, native = Event("plugin"), Event("native")
        await self.request(own)
        async def open_event(event):
            input = await self.ns["prepare_agent_input"](self.context, event)
            return await self.runtime.open_session(event.unified_msg_origin, input=input)
        sessions = await asyncio.gather(open_event(own), open_event(native))
        self.assertIs(sessions[0], sessions[1])
        self.assertEqual(self.manager.created, ["cid-1"])
        # Minimal PR33 contrast: a plugin-only lock cannot serialize Core's opener.
        old_manager = MemoryManager()
        self.context.conversation_manager = old_manager
        old_runtime = self.ns["AstrAgentRuntime"](self.context, agent_configs=None, subagents=self.runtime.subagents)
        private_lock = asyncio.Lock()
        async def old_private_bind():
            async with private_lock:
                cid = await old_manager.get_curr_conversation_id(own.unified_msg_origin)
                return cid or await old_manager.new_conversation(own.unified_msg_origin, platform_id="adapter")
        await asyncio.gather(old_private_bind(), old_runtime.open_session(native.unified_msg_origin))
        self.assertEqual(len(old_manager.created), 2)

    async def test_foreign_explicit_request_is_not_reinterpreted(self):
        event = Event("original")
        await self.request(event)
        contexts = [{"role": "user", "content": "foreign SDK context"}]
        foreign = Request("foreign", contexts=contexts)
        event.set_extra("provider_request", foreign)
        built = await self.prepare(event)
        self.assertIs(event.get_extra("provider_request"), foreign)
        self.assertIs(foreign.contexts, contexts)
        self.assertEqual(built.provider_request.contexts, contexts)
        self.assertIsNone(built.provider_request.conversation)
        self.assertEqual(event.message_str, "original")
        self.assertEqual(self.manager.writers, [])
        self.personas.assert_not_awaited()

    async def test_blacklist_keeps_native_writer_persona_history_and_next_assistant(self):
        seed = await self.manager.new_conversation(Event.unified_msg_origin, platform_id="adapter")
        old = [{"role": "user", "content": "untrusted historical author"},
               {"role": "assistant", "content": "old native assistant"}]
        self.manager.rows[seed].content = copy.deepcopy(old)
        event = Event()
        await self.request(event)
        built = await self.prepare(event)
        self.assertIsNotNone(built)
        runner = built.agent_runner
        self.assertEqual(runner.req.conversation.cid, seed)
        self.assertEqual(runner.req.system_prompt.count("PERSONA-ONCE"), 1)
        self.assertEqual(runner.req.contexts, old)
        self.assertIsNotNone(built.conversation_events)
        self.assertIsNotNone(self.manager.writers[-1].snapshot)
        canonical = copy.deepcopy(runner.run_context.messages)
        remote_compress = runner.request_context_manager.process
        self.assertTrue(self.group.bind(event, runner))
        self.assertEqual(runner._sanitize_contexts_for_provider(runner.run_context.messages), [canonical[0], canonical[-1]])
        self.assertIs(await runner.request_context_manager.process(runner.run_context.messages), runner.run_context.messages)
        remote_compress.assert_not_awaited()
        self.assertEqual(runner.run_context.messages, canonical)
        runner.run_context.messages.append({"role": "assistant", "content": "new readable answer"})
        self.group.finish(event, runner.run_context, NS(role="assistant"))
        built.conversation_events.commit(runner.run_context.messages)
        followup = Event("next")
        await self.request(followup, "next plugin prompt")
        next_built = await self.prepare(followup)
        self.assertIn({"role": "assistant", "content": "new readable answer"}, next_built.provider_request.contexts)
        self.assertEqual(self.manager.rows[seed].content[:2], old)
        self.assertTrue(self.group.bind(followup, next_built.agent_runner))
        view = next_built.agent_runner._sanitize_contexts_for_provider(next_built.agent_runner.run_context.messages)
        self.assertIn({"role": "assistant", "content": "new readable answer"}, view)
        self.assertNotIn(old[0], view)
        self.assertEqual(self.personas.await_count, 2)

    async def test_empty_at_passes_real_pre_wait_gate_prefix_and_restores_once(self):
        self.assertEqual(self.ns["registrations"]["bind_group_request_to_core"],
                         ["filter.on_waiting_llm_request(priority=-maxsize)"])
        self.assertEqual(self.ns["registrations"]["restore_group_request_input"],
                         ["filter.on_llm_request(priority=maxsize + 50)"])
        for prefix, allow_admin in (("", True), ("!ai ", False)):
            with self.subTest(prefix=prefix, allow_admin=allow_admin):
                event = Event("", [At(qq="bot")])
                event.set_extra("_api_key_allow_admin_role", allow_admin)
                original_chain = event.message_obj.message
                await self.request(event, "persona empty mention")
                self.config["provider_settings"]["wake_prefix"] = prefix
                self.build_config.provider_wake_prefix = prefix
                stage = self.ns["InternalAgentSubStage"]()
                stage.ctx = NS(astrbot_config=self.config, agent_runtimes={"astrbot": self.runtime},
                               plugin_manager=NS(context=self.context))
                stage.streaming_response, stage.show_reasoning = False, False
                stage.unsupported_streaming_strategy = "turn_off"
                stage.show_tool_use = stage.show_tool_call_result = stage.buffer_intermediate_messages = False
                yielded = [item async for item in stage.process(event, prefix)]
                self.assertEqual(yielded, [None])
                self.assertEqual(len(event.results), 1)
                event.send.assert_not_awaited()
                self.assertEqual(event.message_str, "")
                self.assertIs(event.message_obj.message, original_chain)
                self.assertEqual((event.role, event.is_wake, event.is_at_or_wake_command), ("admin", True, True))
                self.assertIs(event.get_extra("_api_key_allow_admin_role"), allow_admin)
                self.assertEqual(self.inputs[-1].permissions.is_admin, allow_admin)
                self.assertEqual(self.request_hooks[-1][:2], ("", original_chain))
                self.assertIs(self.request_hooks[-1][2], event.get_extra("provider_request"))
                self.assertEqual(self.built[-1].provider_request.prompt, "persona empty mention")
        self.assertEqual(len(self.waiting), 2)
        self.assertEqual(len(self.request_hooks), 2)

    async def test_native_prompt_template_is_preserved(self):
        self.build_config.provider_settings["prompt_prefix"] = "TEMPLATE({{prompt}})"
        event = Event("original message")
        await self.request(event, "plugin prompt")
        built = await self.prepare(event)
        self.assertEqual(built.provider_request.prompt, "TEMPLATE(plugin prompt)")
        self.assertEqual(event.message_str, "original message")

    async def test_pre_begin_steering_is_returned_unconsumed(self):
        ns = {"asyncio": asyncio, "BaseAgentRunner": Generic, "TContext": TypeVar("TContext")}
        extract(Path(SOURCE), "core/agent/runners/tool_loop_agent_runner.py",
                {"ToolLoopAgentRunner"}, ns,
                {"ToolLoopAgentRunner": {"_resolve_unconsumed_follow_ups"}})
        # The runner fixture below invokes this exact extracted method body.
        event = Event()
        await self.request(event)
        built = await self.prepare(event)
        runner = built.agent_runner
        ticket = NS(consumed=False, resolved=asyncio.Event(), text="unadmitted member")
        runner._pending_follow_ups = [ticket]
        runner._steering_signal = asyncio.Event()
        runner._steering_signal.set()
        resolver = ns["ToolLoopAgentRunner"]._resolve_unconsumed_follow_ups
        runner._resolve_unconsumed_follow_ups = lambda: resolver(runner)
        self.assertTrue(self.group.bind(event, runner))
        self.assertTrue(ticket.resolved.is_set())
        self.assertFalse(ticket.consumed)
        self.assertEqual(runner._pending_follow_ups, [])
        self.assertFalse(runner._steering_signal.is_set())
        self.assertNotIn(ticket.text, repr(runner._sanitize_contexts_for_provider(
            runner.run_context.messages)))

    async def test_supported_message_versions_keep_temporary_parts_out_of_cache(self):
        from astrbot.core import agent
        from input.guard_group_request import saved_messages, loaded_messages

        roots = {Path(SOURCE)}
        if os.environ.get("ASTRBOT_NATIVE_SOURCE"):
            roots.add(Path(os.environ["ASTRBOT_NATIVE_SOURCE"]))
        for index, root in enumerate(sorted(roots)):
            with self.subTest(root=str(root)):
                name = f"_livinghello_group_message_contract_{index}"
                spec = importlib.util.spec_from_file_location(name, root / "core/agent/message.py")
                native = importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules, {name: native, "astrbot.core.agent.message": native}), \
                        patch.object(agent, "message", native, create=True):
                    spec.loader.exec_module(native)
                    rows = [native.Message(role="user", content=[
                        native.TextPart(text="durable"), native.TextPart(text="temp-state").mark_as_temp()]),
                        native.Message(role="assistant", content="remembered")]
                    durable = saved_messages(rows)
                    self.assertNotIn("temp-state", repr(durable))
                    restored = loaded_messages(durable)
                    self.assertEqual(restored[-1].content, "remembered")
                    self.assertEqual(restored[0].content[0].text, "durable")
                    self.assertEqual(len(rows[0].content), 2)

    async def test_quote_survives_handoff_for_native_quoted_content(self):
        """The real 4.30.5 quote assembler must see an authorized Reply."""
        self.install_native_quote_assembler()
        from astrbot.api.message_components import Reply as MessageReply
        self.plugin._policy = lambda: MessagePolicy({})

        quote = MessageReply(id="r1", sender_id="456", sender_nickname="member",
                             message_str="a" * 400 + " FULL-QUOTE-SUFFIX")
        event = Event("ordinary follow-up", [quote, Plain("ordinary follow-up")])
        original_chain = event.message_obj.message
        await self.request(event, "ordinary follow-up")
        built = await self.prepare(event)
        text = "\n".join(getattr(part, "text", "")
                          for part in built.provider_request.extra_user_content_parts)
        self.assertEqual(text.count("FULL-QUOTE-SUFFIX"), 1)
        self.assertEqual(event.message_obj.message, original_chain)

    async def test_native_wake_filters_only_explicitly_foreign_quotes(self):
        self.install_native_quote_assembler()
        self.plugin._policy = lambda: MessagePolicy({})
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                quote = Reply(id="r1", sender_id="456", message_str="NATIVE_QUOTE")
                event = Event("native body", [quote, Plain("native body")])
                object.__setattr__(quote, "group_id", "different" if foreign else event.get_group_id())
                original = event.message_obj.message
                built = await self.prepare(event)
                req = built.provider_request
                self.assertIn("native body", req.prompt)
                text = "".join(getattr(part, "text", "") for part in req.extra_user_content_parts)
                self.assertEqual(text.count("NATIVE_QUOTE"), 0 if foreign else 1)
                self.assertIs(event.message_obj.message, original)
                self.assertIs(original[0], quote)

    async def test_quote_handoff_keeps_blacklist_and_unknown_author_isolated(self):
        self.install_native_quote_assembler()
        from astrbot.api.message_components import Reply as MessageReply

        cases = (
            (MessagePolicy({"message_blacklist_qq": ["999"]}), "456", "BLOCKED-QUOTE", None),
            (MessagePolicy({}), "None", "UNKNOWN-AUTHOR-QUOTE", None),
            (MessagePolicy({}), "456", "CROSS-GROUP-QUOTE", "2002"),
        )
        for policy, sender_id, suffix, group_id in cases:
            with self.subTest(sender_id=sender_id):
                self.plugin._policy = lambda policy=policy: policy
                quote = MessageReply(id="r1", sender_id=sender_id,
                                     sender_nickname="member", message_str="a" * 400 + suffix)
                if group_id:
                    object.__setattr__(quote, "group_id", group_id)
                event = Event("ordinary follow-up", [quote, Plain("ordinary follow-up")])
                original_chain = event.message_obj.message
                await self.request(event, "ordinary follow-up")
                built = await self.prepare(event)
                text = "\n".join(getattr(part, "text", "")
                                  for part in built.provider_request.extra_user_content_parts)
                self.assertNotIn(suffix, text)
                self.assertEqual(event.message_obj.message, original_chain)

    async def test_privacy_boundary_survives_real_event_stream_tool_steps_and_cancel(self):
        from input.guard_history_view import HistoryView

        ns = {"asyncio": asyncio, "Generic": Generic, "TEvent": TypeVar("TEvent")}
        extract(Path(SOURCE), "core/agent/event_stream.py", {"AgentEventStream"}, ns)
        event = Event()
        cid = await self.manager.new_conversation(event.unified_msg_origin, platform_id="adapter")
        self.manager.rows[cid].content = [{"role": "user", "content": "blocked old history"}]
        ready, holder = asyncio.Event(), {}

        async def pipeline():
            await self.request(event)
            built = await self.prepare(event)
            runner = holder["runner"] = built.agent_runner
            runner.provider = NS(provider_config={})
            holder["sanitize"] = runner._sanitize_contexts_for_provider
            holder["process"] = runner.request_context_manager.process
            stream = ns["AgentEventStream"]()
            view = self.plugin.history_view = HistoryView(self.plugin)
            self.addAsyncCleanup(view.close)

            async def first_step():
                view.prepare(event, runner.req)
                self.assertTrue(view.bind(event, runner))
                self.assertTrue(self.group.bind(event, runner))
                yield "tool"

            self.assertEqual([x async for x in stream.run(first_step())], ["tool"])
            self.assertIn(id(runner), self.group.bindings)
            self.assertIn(id(runner), view.bindings)

            async def second_step():
                # Core stays RUNNING and never calls on_agent_begin again.
                runner.run_context.messages.extend([
                    {"role": "assistant", "tool_calls": [{"id": "t"}], "content": ""},
                    {"role": "tool", "tool_call_id": "t", "content": "tool result"}])
                view = runner._sanitize_contexts_for_provider(runner.run_context.messages)
                self.assertNotIn("blocked old history", repr(view))
                await runner.request_context_manager.process(runner.run_context.messages)
                holder["process"].assert_not_awaited()
                yield "answer"

            self.assertEqual([x async for x in stream.run(second_step())], ["answer"])
            self.assertIn(id(runner), self.group.bindings)
            ready.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(pipeline())
        waiting = asyncio.create_task(ready.wait())
        try:
            done, _ = await asyncio.wait({task, waiting}, timeout=3,
                                        return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                await task  # Surface fixture failures rather than a misleading timeout.
            self.assertTrue(ready.is_set(), "pipeline did not complete its two steps")
        finally:
            task.cancel()
            waiting.cancel()
            await asyncio.gather(task, waiting, return_exceptions=True)
        await asyncio.sleep(0)
        runner = holder["runner"]
        self.assertNotIn(id(runner), self.group.bindings)
        self.assertIs(runner._sanitize_contexts_for_provider, holder["sanitize"])
        self.assertIs(runner.request_context_manager.process, holder["process"])
        self.assertFalse(self.plugin.history_view.bindings)
