"""Group admission and private send views, with no host initialization or network."""
import asyncio
import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from gate.guard_message_policy import MessagePolicy, event_source
from input.guard_group_request import GroupRequests, KEY, NATIVE_KEY, OWNER_KEY, MAX_ROUNDS
from integrations.guard_steering import decision


class Event:
    def __init__(self, text="question", sender="123", origin="qq:group:1001"):
        self.message_str, self.sender, self.unified_msg_origin = text, sender, origin
        self.message_obj = SimpleNamespace(message=[SimpleNamespace(text=text)])
        self.extra, self.stopped = {}, False
        self.is_at_or_wake_command, self.call_llm = False, False

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_group_id(self):
        return "1001"

    def get_sender_id(self):
        return self.sender

    def get_platform_name(self):
        return "aiocqhttp"

    def stop_event(self):
        self.stopped = True

    def request_llm(self, *, prompt):
        return SimpleNamespace(prompt=prompt, conversation=None)


class Plugin:
    def __init__(self, **policy):
        self.config = {"agent": {"runtime": "astrbot", "config": {}},
                       "provider_settings": {"wake_prefix": "/ask "},
                       "wake_prefix": ["/"]}
        self.context = SimpleNamespace(get_config=lambda **_: self.config,
                                       persona_manager=SimpleNamespace(personas_v3=[]))
        self.policy = MessagePolicy(dict(message_blacklist_qq=["999"], **policy))

    def _policy(self):
        return self.policy

    def _event_policy(self, event):
        return self.policy.check(**event_source(event))

    def _policy_send_reason(self, event):
        result = self._event_policy(event)
        return "" if result["reply_allowed"] else result["reason"]


def runner_for(event, *, cid="c1", body="current"):
    event.set_extra("_default_event_prompt", True)
    event.set_extra("_trace_persona_id", "persona")
    rows = [{"role": "system", "content": "persona instructions"},
            {"role": "user", "content": "unverified old member"},
            {"role": "assistant", "content": "unverified old reply"},
            {"role": "user", "content": body}]
    runner = SimpleNamespace(
        req=SimpleNamespace(conversation=SimpleNamespace(cid=cid)),
        run_context=SimpleNamespace(messages=rows, context=SimpleNamespace(event=event)),
        request_context_manager=SimpleNamespace(process=AsyncMock(return_value=[])),
        _sanitize_contexts_for_provider=lambda rows: rows, stopped=False)
    runner.request_stop = lambda: setattr(runner, "stopped", True)
    event.set_extra(NATIVE_KEY, runner.req)
    event.set_extra(OWNER_KEY, asyncio.current_task())
    return runner


class GroupRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin, self.event = Plugin(), Event()
        self.service = GroupRequests(self.plugin)

    def tearDown(self):
        self.service.close()

    async def test_handoff_restores_original_event_and_keeps_native_conversation(self):
        event = self.event
        original = event.message_obj.message
        request = self.service.create(event, "merged question")
        event.set_extra("provider_request", request)
        event.set_extra("_consumed_provider_prefix", "old")
        self.service.handoff(event)
        self.assertIsNone(event.get_extra("provider_request"))
        self.assertEqual(event.message_str, "ask merged question")
        self.assertFalse(event.is_at_or_wake_command)
        self.assertFalse(event.call_llm)
        native = SimpleNamespace(prompt="PREFIX: merged question", conversation=SimpleNamespace(
            cid="native", user_id=event.unified_msg_origin), contexts=["original history"])
        event.set_extra("provider_request", native)
        event.set_extra("_default_event_prompt", False)
        self.service.prepared(event, native)
        self.assertEqual(native.prompt, "PREFIX: merged question")
        self.assertEqual(native.contexts, ["original history"])
        self.assertEqual(event.message_str, "question")
        self.assertIs(event.message_obj.message, original)
        self.assertEqual(event.get_extra("_consumed_provider_prefix"), "old")
        self.assertEqual(event.get_extra("_livinghello_group_conversation_id"), "native")
        self.assertFalse(self.service.pending)

    async def test_empty_mention_and_cancelled_preparation_restore_input(self):
        for cancel in (False, True):
            event, ready, end = Event(""), asyncio.Event(), asyncio.Event()
            original = event.message_obj.message

            async def prepare():
                event.set_extra("provider_request", self.service.create(event, "persona prompt"))
                self.service.handoff(event)
                ready.set()
                await end.wait()

            task = asyncio.create_task(prepare())
            await ready.wait()
            self.assertEqual(event.message_str, "ask persona prompt")
            if cancel:
                task.cancel()
            else:
                end.set()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)
            self.assertEqual(event.message_str, "")
            self.assertIs(event.message_obj.message, original)

    async def test_foreign_requests_and_other_runtimes_are_unchanged(self):
        for other_runtime in (False, True):
            event = Event()
            request = self.service.create(event, "ours")
            explicit = request if other_runtime else SimpleNamespace(prompt="foreign")
            event.set_extra("provider_request", explicit)
            if other_runtime:
                self.plugin.config["agent"]["runtime"] = "third-party"
            self.service.handoff(event)
            self.assertIs(event.get_extra("provider_request"), explicit)
            self.assertEqual(event.message_str, "question")

    async def test_missing_or_foreign_native_binding_is_rejected(self):
        for conversation in (None, SimpleNamespace(cid="x", user_id="other")):
            event = Event()
            event.set_extra("provider_request", self.service.create(event, "ours"))
            self.service.handoff(event)
            event.set_extra("_default_event_prompt", True)
            native = SimpleNamespace(conversation=conversation)
            event.set_extra("provider_request", native)
            self.service.prepared(event, native)
            self.assertTrue(event.stopped)
            self.assertEqual(event.message_str, "question")

    async def test_member_block_keeps_persona_current_turn_and_native_history_intact(self):
        runner = runner_for(self.event)
        original = copy.deepcopy(runner.run_context.messages)
        compressor = runner.request_context_manager.process
        self.assertTrue(self.service.bind(self.event, runner))
        sent = runner._sanitize_contexts_for_provider(runner.run_context.messages)
        self.assertEqual([m["content"] for m in sent], ["persona instructions", "current"])
        self.assertIs(await runner.request_context_manager.process(
            runner.run_context.messages, trusted_token_usage=99999), runner.run_context.messages)
        compressor.assert_not_awaited()
        self.assertEqual(runner.run_context.messages, original)
        self.assertIsNotNone(runner.req.conversation)
        self.assertEqual(decision(self.plugin, self.event, Event()),
                         (False, "private_group_requires_admission"))

    async def test_verified_previous_round_visible_to_next_allowed_member(self):
        first = runner_for(self.event)
        self.service.bind(self.event, first)
        first.run_context.messages.append({"role": "assistant", "content": "my previous answer"})
        self.service.finish(self.event, first.run_context, SimpleNamespace(role="assistant"))
        event = Event(sender="456")
        second = runner_for(event, body="what did you just say")
        second.run_context.messages[1:3] = copy.deepcopy(first.run_context.messages[3:])
        self.service.bind(event, second)
        sent = second._sanitize_contexts_for_provider(second.run_context.messages)
        self.assertEqual([m["content"] for m in sent], [
            "persona instructions", "current", "my previous answer", "what did you just say"])
        self.assertNotIn("unverified old", repr(sent))

    async def test_reset_same_cid_invalidates_cached_tool_and_assistant_history(self):
        first = runner_for(self.event)
        self.service.bind(self.event, first)
        first.run_context.messages += [
            {"role": "assistant", "tool_calls": [{"id": "t"}], "content": ""},
            {"role": "tool", "tool_call_id": "t", "content": "deleted tool result"},
            {"role": "assistant", "content": "deleted answer"}]
        self.service.finish(self.event, first.run_context, SimpleNamespace(role="assistant"))
        self.assertTrue(self.service.history)
        event = Event()
        after_reset = runner_for(event)
        after_reset.run_context.messages[1:-1] = []
        self.service.bind(event, after_reset)
        self.assertFalse(self.service.history)
        self.assertNotIn("deleted", repr(after_reset._sanitize_contexts_for_provider(
            after_reset.run_context.messages)))

    async def test_scope_changes_never_reuse_previous_round(self):
        first = runner_for(self.event)
        self.service.bind(self.event, first)
        first.run_context.messages.append({"role": "assistant", "content": "previous"})
        self.service.finish(self.event, first.run_context, SimpleNamespace(role="assistant"))
        for change in ("cid", "umo", "persona", "policy"):
            with self.subTest(change=change):
                event = Event(origin="other" if change == "umo" else self.event.unified_msg_origin)
                runner = runner_for(event, cid="other" if change == "cid" else "c1")
                if change == "persona":
                    event.set_extra("_trace_persona_id", "other")
                if change == "policy":
                    self.plugin.policy.refresh({"message_blacklist_qq": ["888"]})
                self.service.bind(event, runner)
                sent = runner._sanitize_contexts_for_provider(runner.run_context.messages)
                self.assertNotIn("previous", repr(sent))
                self.service.release(runner)

    async def test_skills_requery_copy_does_not_expose_old_log(self):
        runner = runner_for(self.event)
        self.service.bind(self.event, runner)
        rows = copy.deepcopy(runner.run_context.messages)
        rows += [{"role": "assistant", "tool_calls": [{"id": "t"}], "content": ""},
                 {"role": "tool", "tool_call_id": "t", "content": "tool result"},
                 {"role": "user", "content": "provide arguments"}]
        sent = runner._sanitize_contexts_for_provider(rows)
        self.assertNotIn("unverified", repr(sent))
        self.assertEqual(sent[-1]["content"], "provide arguments")
        self.assertEqual(sent[-2]["tool_call_id"], "t")

    async def test_reasoning_retry_uses_safe_rounds_not_native_contexts(self):
        from reply.guard_reasoning_retry import ReasoningRetry, REQUEST_KEY

        event = self.event
        runner = runner_for(event)
        self.service.bind(event, runner)
        self.plugin.group_requests = self.service
        runner.req.contexts = copy.deepcopy(runner.run_context.messages[1:-1])
        runner.req.prompt = "current"
        event.set_extra(REQUEST_KEY, runner.req)
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=SimpleNamespace(
            completion_text="recovered", reasoning_content="")))
        retry = ReasoningRetry(self.plugin)
        retry.candidate_ids = lambda: ["p"]
        retry._provider = lambda _: provider
        retry._skip_reason = lambda _: ""
        response = SimpleNamespace(completion_text="", reasoning_content="thinking")
        self.assertTrue(await retry.recover(event, runner.run_context, response))
        self.assertEqual(provider.text_chat.call_args.kwargs["contexts"], [])
        self.assertEqual(provider.text_chat.call_args.kwargs["prompt"], "current")
        provider.text_chat.reset_mock()
        event.set_extra("_livinghello_reasoning_retry", None)
        self.plugin.policy.refresh({"message_blacklist_qq": ["888"]})
        response.completion_text, response.result_chain = "", None
        self.assertFalse(await retry.recover(event, runner.run_context, response))
        provider.text_chat.assert_not_awaited()

    async def test_lost_anchor_or_changed_authorization_stops_instead_of_leaking(self):
        for change in ("anchor", "policy", "sender"):
            event = Event()
            runner = runner_for(event)
            self.service.bind(event, runner)
            rows = runner.run_context.messages
            if change == "anchor":
                rows = rows[:-1]
            elif change == "policy":
                self.plugin.policy.refresh({"message_blacklist_qq": ["888"]})
            else:
                event.sender = "888"
            with self.assertRaises(RuntimeError):
                runner._sanitize_contexts_for_provider(rows)
            self.assertTrue(runner.stopped)
            self.service.release(runner)

    async def test_cancel_and_errors_are_not_reused_and_task_exit_unwraps(self):
        for ending in ("cancelled", "error", "silence"):
            event = Event()
            runner = runner_for(event)
            self.service.bind(event, runner)
            runner.run_context.messages.append({"role": "assistant", "content": "discard"})
            runner.run_context.run_end_reason = ending
            event.set_extra("_livinghello_intentional_silence", ending == "silence")
            self.service.finish(event, runner.run_context, SimpleNamespace(role="assistant"))
            self.assertFalse(self.service.history)
            self.assertFalse(self.service.bindings)
        event, ready = Event(), asyncio.Event()
        runner = runner_for(event)
        original = runner._sanitize_contexts_for_provider

        async def work():
            event.set_extra(OWNER_KEY, asyncio.current_task())
            self.service.bind(event, runner)
            ready.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(work())
        await ready.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertIs(runner._sanitize_contexts_for_provider, original)

    async def test_cache_is_bounded_and_plugin_close_restores_pending_event(self):
        canonical = []
        for index in range(MAX_ROUNDS + 2):
            event = Event()
            runner = runner_for(event, body=str(index))
            runner.run_context.messages[1:3] = copy.deepcopy(canonical)
            self.service.bind(event, runner)
            runner.run_context.messages.append({"role": "assistant", "content": str(index)})
            canonical = copy.deepcopy(runner.run_context.messages[1:])
            self.service.finish(event, runner.run_context, SimpleNamespace(role="assistant"))
        self.assertEqual(len(next(iter(self.service.history.values()))), MAX_ROUNDS)
        event = Event()
        event.set_extra("provider_request", self.service.create(event, "pending"))
        self.service.handoff(event)
        self.service.close()
        self.assertEqual(event.message_str, "question")
        self.assertTrue(event.stopped)
        self.assertFalse(self.service.history)

    async def test_unrelated_explicit_contexts_are_not_projected_or_captured(self):
        runner = runner_for(self.event)
        self.event.set_extra(NATIVE_KEY, None)
        original = runner._sanitize_contexts_for_provider
        self.assertTrue(self.service.bind(self.event, runner))
        self.assertIs(runner._sanitize_contexts_for_provider, original)
        incoming = Event()
        incoming.set_extra(KEY, {"phase": "created"})
        self.assertEqual(decision(self.plugin, self.event, incoming),
                         (False, "group_request_requires_admission"))
