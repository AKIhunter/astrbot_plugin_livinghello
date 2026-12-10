"""AstrBot 4.30.x 回退绑定：runtime 会话优先，step 栈形状变化不丢绑定。"""
import asyncio
from contextlib import aclosing
from types import SimpleNamespace
import textwrap
import unittest
from unittest.mock import patch

from reply.guard_reply_fallback import find_current_runner
import test_reply_fallback as fixtures

HOST_PATH = "/virtual/astrbot/core/agent/runners/tool_loop_agent_runner.py"


class EventStream:
    """复刻 4.30.x AgentEventStream.run 的独立任务边界。"""

    async def run(self, source):
        queue = asyncio.Queue()

        async def produce():
            try:
                async for item in source:
                    await queue.put(item)
            finally:
                await queue.put(None)

        producer = asyncio.create_task(produce())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    await producer
                    return
                yield item
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)


def host_class(source, name):
    """按宿主真实文件路径编译，栈扫描的模块名与函数名才可验证。"""
    namespace = {
        "aclosing": aclosing,
        "EventStream": EventStream,
        "find_current_runner": find_current_runner,
    }
    exec(compile(textwrap.dedent(source), HOST_PATH, "exec"), namespace)
    return namespace[name]


class Runner4302:
    """4.30.x 形状：step 经独立任务驱动 _native_step，钩子在 _native_step 内。"""

    def __init__(self, outcomes, event, retry):
        self.outcomes = list(outcomes)
        self.event, self.retry = event, retry
        self.calls, self.located, self.bind_results = [], [], []
        self.provider = SimpleNamespace(meta=lambda: SimpleNamespace(id="main"),
                                        get_model=lambda: "fixture-main",
                                        provider_config={"id": "main"})
        self.fallback_providers = []
        self.request_max_retries = 5
        self.run_context = SimpleNamespace(messages=[{"role": "user", "content": "test"}])
        self._events = EventStream()
        self.hooks = SimpleNamespace(on_agent_begin=self.begin)

    def attach_runtime(self, session_id="conversation-1"):
        runtime = SimpleNamespace(_sessions={
            ("main", session_id): SimpleNamespace(id=session_id, _runner=self),
        })
        self.run_context.context = SimpleNamespace(
            _runtime=runtime,
            agent_session=SimpleNamespace(runtime="astrbot", session_id=session_id),
        )

    async def begin(self, context):
        self.located.append(find_current_runner(context))
        self.bind_results.append(self.retry.bind_current(self.event, context))

    async def step(self):
        async with aclosing(self._events.run(self._native_step())) as responses:
            async for response in responses:
                yield response

    async def _native_step(self):
        await self.hooks.on_agent_begin(self.run_context)
        yield "done"

    def _is_stop_requested(self):
        return getattr(self, "aborted", False)

    def request_stop(self):
        self.aborted = True

    def _sanitize_malformed_tool_calls(self, item):
        pass

    async def _iter_llm_responses(self, **kwargs):
        self.calls.append((self.provider, self.request_max_retries, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        for item in outcome if isinstance(outcome, list) else [outcome]:
            yield item

    async def _iter_llm_responses_with_fallback(self):
        async for item in self._iter_llm_responses():
            yield item


class TimedRunner4302(Runner4302):
    """首次请求悬停到首输出超时，第二次正常返回。"""

    async def _iter_llm_responses(self, **kwargs):
        self.calls.append((self.provider, self.request_max_retries, kwargs))
        if len(self.calls) == 1:
            await asyncio.Future()
        yield fixtures.response("成功回答")


class ReplyFallback4302Tests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ReplyFallbackTests.asyncSetUp
    asyncTearDown = fixtures.ReplyFallbackTests.asyncTearDown
    make_event = fixtures.ReplyFallbackTests.make_event

    async def drive(self, runner):
        return [item async for item in runner.step()]

    async def test_runtime_session_binds_runner_without_step_frame(self):
        runner = Runner4302([fixtures.response()], self.event, self.retry)
        runner.attach_runtime()
        self.assertEqual(await self.drive(runner), ["done"])
        self.assertIs(runner.located[0], runner)
        self.assertEqual(runner.bind_results, [True])
        self.assertIn(id(runner), self.retry.bindings)

    async def test_native_step_stack_resolves_runner_without_runtime_session(self):
        runner_cls = host_class("""
            class Runner4302Shape:
                def __init__(self, events, hooks, run_context):
                    self._events, self.hooks = events, hooks
                    self.run_context = run_context

                async def step(self):
                    async with aclosing(self._events.run(self._native_step())) as responses:
                        async for response in responses:
                            yield response

                async def _native_step(self):
                    await self.hooks.on_agent_begin(self.run_context)
                    yield "done"
        """, "Runner4302Shape")
        run_context = SimpleNamespace(messages=[])
        located = []

        async def locate(context):
            located.append(find_current_runner(context))

        runner = runner_cls(EventStream(), SimpleNamespace(on_agent_begin=locate),
                            run_context)
        await self.drive(runner)
        self.assertIs(located[0], runner)

    async def test_legacy_step_stack_still_resolves_runner(self):
        runner_cls = host_class("""
            class Runner429:
                async def step(self):
                    self.located.append(find_current_runner(self.run_context))
                    yield "done"
        """, "Runner429")
        runner = runner_cls()
        runner.located = []
        runner.run_context = SimpleNamespace(messages=[])
        await self.drive(runner)
        self.assertIs(runner.located[0], runner)

    async def test_wrong_run_context_is_not_bound_from_session(self):
        context = SimpleNamespace(messages=[])
        stale = SimpleNamespace(run_context=object())
        runtime = SimpleNamespace(_sessions={
            ("main", "conversation-1"): SimpleNamespace(
                id="conversation-1", _runner=stale),
        })
        context.context = SimpleNamespace(
            _runtime=runtime,
            agent_session=SimpleNamespace(runtime="astrbot",
                                          session_id="conversation-1"),
        )
        self.assertIsNone(find_current_runner(context))

    async def test_first_output_timeout_and_retry_trigger_after_binding(self):
        runner = TimedRunner4302([], self.event, self.retry)
        runner.attach_runtime()
        budgets = []
        original_wait_for = asyncio.wait_for

        async def timed_wait_for(awaitable, timeout):
            budgets.append(timeout)
            if len(budgets) == 1:
                try:
                    return await original_wait_for(awaitable, 0.001)
                except TimeoutError:
                    self.now[0] += timeout
                    raise
            return await awaitable

        records = []
        with patch("reply.guard_reply_fallback.asyncio.wait_for", side_effect=timed_wait_for), \
                patch("reply.guard_reply_fallback.emit",
                      side_effect=lambda event, feature, status, **meta:
                      records.append((feature, status, meta))):
            await self.drive(runner)
            result = [item async for item in
                      runner._iter_llm_responses_with_fallback()]
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(runner.bind_results, [True])
        self.assertEqual(budgets[0], 15)
        self.assertEqual(result[-1].completion_text, "成功回答")
        self.assertEqual(self.event.get_extra("_livinghello_reply_retry")["retries"], 1)
        self.assertEqual(runner.request_max_retries, 5)
        self.assertFalse([row for row in records if row[1] == "uncollected"])

    async def test_missing_runner_and_methods_report_distinct_reasons(self):
        reasons = []
        with patch("reply.guard_reply_fallback.emit",
                   side_effect=lambda event, feature, status, **meta:
                   reasons.append(meta.get("reason"))):
            self.assertFalse(self.retry.bind_current(
                self.event, SimpleNamespace(context=None)))
            runner = SimpleNamespace(
                _iter_llm_responses=lambda **kwargs: None,
                _iter_llm_responses_with_fallback=lambda: None,
            )
            runner.run_context = SimpleNamespace(
                context=SimpleNamespace(
                    _runtime=SimpleNamespace(_sessions={
                        ("main", "c1"): SimpleNamespace(id="c1", _runner=runner)}),
                    agent_session=SimpleNamespace(session_id="c1"),
                ),
                messages=[],
            )
            self.assertFalse(self.retry.bind_current(self.event, runner.run_context))
        self.assertEqual(reasons, ["runner_not_found", "unsupported_runner"])
