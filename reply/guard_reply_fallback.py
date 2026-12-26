"""事件局部主模型重试：不重放Agent、工具、请求钩子或平台发送。"""
from __future__ import annotations

import asyncio
import random
import sys
import time

from astrbot.api.provider import LLMResponse
from astrbot.core.platform.message_type import MessageType

try:
    from ..event_compat import set_extra as set_compat_extra
except ImportError:
    if __package__ and "." in __package__:
        raise
    from event_compat import set_extra as set_compat_extra

try:
    from .guard_reply_health import (
        ERROR_LABELS, FAIL_REPORT, KEY, NO_REPLY_TOKEN, NOT_AN_ERROR,
        RETRY_THEN_ROTATE, ROTATE_NOW_REPORT, classify,
    )
    from ..observability.guard_request_trace import emit
except ImportError:
    from reply.guard_reply_health import (
        ERROR_LABELS, FAIL_REPORT, KEY, NO_REPLY_TOKEN, NOT_AN_ERROR,
        RETRY_THEN_ROTATE, ROTATE_NOW_REPORT, classify,
    )
    from observability.guard_request_trace import emit


_RUNNER_MODULE = "/agent/runners/tool_loop_agent_runner.py"
_RUNNER_STEPS = frozenset({"step", "_native_step", "_step"})


def find_current_runner(run_context):
    """优先用 run_context 所属执行会话定位 runner，旧宿主再退回栈扫描。"""
    runner = _runner_from_context(run_context)
    if runner is not None:
        return runner
    # 旧宿主与直接调用 step_until_done 的入口不挂 runtime 会话，只能看调用栈；
    # 4.30 把 step 拆成 _native_step 并放进独立任务，故同时接受内部步骤帧。
    frame = sys._getframe(1)
    try:
        for _ in range(32):
            if frame is None:
                break
            runner = frame.f_locals.get("self")
            if (frame.f_code.co_filename.replace("\\", "/").endswith(_RUNNER_MODULE)
                    and frame.f_code.co_name in _RUNNER_STEPS
                    and getattr(runner, "run_context", None) is run_context):
                return runner
            frame = frame.f_back
    finally:
        del frame
    return None


def _runner_from_context(run_context):
    """4.30.x 在 run_context 上显式携带 runtime/session，可直接取到唯一 runner。"""
    context = getattr(run_context, "context", None)
    runtime = getattr(context, "_runtime", None)
    session_ref = getattr(context, "agent_session", None)
    session_id = getattr(session_ref, "session_id", None)
    sessions = getattr(runtime, "_sessions", None)
    if isinstance(sessions, dict):
        # 会话注册表同时含主会话与子代理；只认 run_context 身份完全一致的 runner。
        for session in tuple(sessions.values()):
            if (session_id is not None
                    and getattr(session, "id", None) != session_id):
                continue
            runner = getattr(session, "_runner", None)
            if getattr(runner, "run_context", None) is run_context:
                return runner
    active_turn = getattr(runtime, "active_turn", None)
    event = getattr(context, "event", None)
    umo = getattr(event, "unified_msg_origin", None)
    if callable(active_turn) and isinstance(umo, str):
        turn = active_turn(umo)
        runner = getattr(getattr(turn, "session", None), "_runner", None)
        if getattr(runner, "run_context", None) is run_context:
            return runner
    return None


class ReplyFallback:
    RETRIES = 5
    # 只有一个模型时，重试同一次就够；五次同一模型既救不回来，也最烧上下文。
    SINGLE_MODEL_RETRIES = 1
    COOLDOWN = 60
    CALL_TIMEOUT = 60
    PRIMARY_FIRST_OUTPUT_TIMEOUT = 15
    DEADLINE = 540
    CAPACITY = 16

    def __init__(self, plugin, *, clock=time.monotonic, sleep=asyncio.sleep):
        self.plugin, self.clock, self.sleep = plugin, clock, sleep
        self.closed = False
        self.bindings, self.tasks = {}, set()

    def primary_first_output_timeout(self):
        """每次调用读当前配置，保存即生效；旧配置缺项沿用15秒。"""
        return self.configured_timeout(self.plugin.config, default=self.PRIMARY_FIRST_OUTPUT_TIMEOUT)

    @staticmethod
    def configured_timeout(config, *, default=15):
        """控制台载入证据与生成调用共用取值逻辑，不创建请求或后台任务。"""
        value = config.get("reply_primary_timeout_seconds")
        if type(value) is not int:
            return default
        return max(1, min(60, value))

    def total_retries(self):
        """有回退模型时的总重试次数，跨模型共享同一个预算。"""
        value = (self.plugin.config or {}).get("reply_fallback_total_retries")
        if type(value) is int:
            return max(1, min(8, value))
        return self.RETRIES

    def single_model_retries(self):
        """没有回退模型时只重试一次，避免同一模型空转五次。"""
        value = (self.plugin.config or {}).get("reply_single_model_retries")
        if type(value) is int:
            return max(0, min(3, value))
        return self.SINGLE_MODEL_RETRIES

    @staticmethod
    def unique_candidates(primary, fallbacks):
        """按 provider id 去重，防止回退列表里的同模型被当成另一个候选。"""
        result, seen = [], set()
        for provider in [primary, *(fallbacks or [])]:
            config = getattr(provider, "provider_config", None) or {}
            provider_id = str(config.get("id", "") or "") if isinstance(config, dict) else ""
            key = provider_id or f"object:{id(provider)}"
            if key in seen:
                continue
            seen.add(key)
            result.append(provider)
        return result

    @property
    def enabled(self):
        return not self.closed and self.plugin.config.get("reply_fallback_enabled", False) is True

    def bind_current(self, event, run_context):
        """优先经 run_context 的 runtime 会话绑定，旧宿主再沿当前栈定位。"""
        if not self.enabled or not event.get_extra("_livinghello_reply_approved"):
            return False
        runner = find_current_runner(run_context)
        if runner is not None:
            return self.bind(event, runner)
        emit(event, "reply_retry", "uncollected", reason="runner_not_found")
        return False

    def bind(self, event, runner):
        if not self.enabled or not event.get_extra("_livinghello_reply_approved"):
            return False
        if id(runner) in self.bindings:
            return True
        if len(self.bindings) >= self.CAPACITY:
            emit(event, "reply_retry", "skipped", reason="retry_capacity")
            return False
        boundary = "_iter_llm_responses_with_fallback"
        original = getattr(runner, boundary, None)
        if (not callable(original) or not callable(getattr(runner, "_iter_llm_responses", None))
                or not callable(getattr(runner, "request_stop", None))):
            emit(event, "reply_retry", "uncollected", reason="unsupported_runner")
            return False
        state = event.get_extra("_livinghello_reply_retry")
        if state is None:
            state = {"retries": 0, "delayed": False, "state": "ready",
                     "deadline": self.clock() + self.DEADLINE}
            event.set_extra("_livinghello_reply_retry", state)

        async def wrapped():
            if not self.enabled:
                async for response in original():
                    yield response
                return
            task = asyncio.current_task()
            self.tasks.add(task)
            try:
                async for response in self.responses(event, runner, state):
                    yield response
            finally:
                self.tasks.discard(task)

        had_local = boundary in vars(runner)
        try:
            setattr(runner, boundary, wrapped)
        except (AttributeError, TypeError):
            return False
        self.bindings[id(runner)] = (runner, original, wrapped, had_local)
        owner = (event.get_extra(KEY) or {}).get("owner")
        if owner:
            owner.add_done_callback(lambda _: self.release(runner))
        return True

    def release(self, runner):
        binding = self.bindings.pop(id(runner), None)
        if not binding:
            return
        _, original, wrapped, had_local = binding
        if getattr(runner, "_iter_llm_responses_with_fallback", None) is wrapped:
            if had_local:
                runner._iter_llm_responses_with_fallback = original
            else:
                del runner._iter_llm_responses_with_fallback

    def stop_reason(self, event, runner, state, *, retrying=False):
        health = event.get_extra(KEY) or {}
        plan = event.get_extra("_livinghello_delivery_plan") or {}
        if state.get("state") == "cancelled":
            return state["reason"]
        if not self.enabled:
            return "retry_disabled"
        if health.get("ended") or self.clock() >= state["deadline"]:
            return "retry_deadline"
        if (health.get("sent") or health.get("failed") or plan.get("attempted")
                or event.get_extra("_livinghello_any_send_attempted")):
            return "send_already_attempted"
        if getattr(runner, "_is_stop_requested", lambda: False)():
            return "agent_aborted"
        stopped = getattr(event, "is_stopped", lambda: getattr(event, "stopped", False))()
        if stopped:
            return "event_stopped"
        if self.plugin._delivery().recalled(event):
            return "message_recalled"
        checker = event.get_extra("_livinghello_policy_send_check")
        reason = checker() if callable(checker) else ""
        if reason:
            return reason
        if self.plugin._judged_event(event):
            group = self.plugin._group_key(event)
            # 新消息只刷新上下文；只有撤回、过期或同 owner 窗口内顶替才拦。
            reason = self.plugin._stale_reason(event, group)
            # 兼容旧版闸门把群聊上下文变化混在过期检查中的实现。
            if (reason == "context_changed" and not retrying
                    and event.get_message_type() == MessageType.GROUP_MESSAGE):
                return ""
            return reason
        return ""

    def account(self, event, started):
        elapsed = max(0, self.clock() - started)
        event.set_extra("_livinghello_retry_seconds",
                        (event.get_extra("_livinghello_retry_seconds", 0) or 0) + elapsed)

    async def wait(self, event, runner, state, seconds):
        # 每秒复核一次开关、撤回、权限与上下文；等待不延长普通生成期限。
        started = self.clock()
        try:
            remaining = seconds
            while remaining > 0:
                step = min(1, remaining)
                before = self.clock()
                await self.sleep(step)
                self.account(event, before)
                remaining -= step
                reason = self.stop_reason(event, runner, state, retrying=True)
                if reason:
                    return reason
            return ""
        finally:
            emit(event, "reply_retry_wait", "success",
                 ms=round((self.clock() - started) * 1000, 2))

    @staticmethod
    def chain_visible(response):
        chain = getattr(getattr(response, "result_chain", None), "chain", None)
        for component in chain or ():
            text = getattr(component, "text", None)
            if text is None:
                return True
            if str(text).replace(NO_REPLY_TOKEN, "").strip():
                return True
        return False

    def missing(self, response, event=None):
        """一次性最终响应是否缺少可发送正文。"""
        if response is None or getattr(response, "role", "") == "err":
            return True
        text = str(getattr(response, "completion_text", "") or "").strip()
        if (text and not getattr(response, "is_chunk", False)
                and self.plugin._must_reply(event)
                and NO_REPLY_TOKEN in text
                and not self.chain_visible(response)):
            # 闸门已明确放行时，NO_REPLY 属于可重试的“空回复”，不是正常终点。
            return True
        return not (text or getattr(response, "tools_call_name", None)
                    or self.chain_visible(response))

    def cancel(self, event, runner, state, reason):
        if state.get("state") == "cancelled":
            return  # 终态只记录一次，不能让宿主反复执行空步骤刷满诊断记录。
        metadata = {}
        if reason == "context_changed":
            group = self.plugin._group_key(event)
            judged = event.get_extra("_livinghello_judged_revision")
            if judged is None:
                # 只在旧闸门兼容路径出现：先留锚点，原有 TypeError 行为保持不变。
                rid = str(event.get_extra("_livinghello_request_id") or "")
                self.plugin.logger.warning(
                    "[ReplyFault] code=CONTEXT_CHANGED_TYPEERROR stage=hello "
                    "category=not_an_error disposition=not_an_error%s "
                    "reason=cancel(context_changed) 缺少 _livinghello_judged_revision，"
                    "下一行将抛 TypeError",
                    f" request_id={rid}" if rid else "",
                )
            bumps = int(event.get_extra("_livinghello_early_ack_bumps", 0) or 0)
            metadata = {"judged": judged, "before": judged + bumps,
                        "after": self.plugin.context_revision.get(group, 0),
                        "count": bumps, "source": "retry"}
        state.update(state="cancelled", reason=reason)
        # 正常保护取消不会触发“未回复”误报；期限耗尽保留失败收尾。
        if reason not in {"retry_deadline", "send_already_attempted"}:
            event.set_extra("_livinghello_intentional_silence", reason)
            set_compat_extra(event, "_livinghello_delivery_blocked", reason)
        emit(event, "reply_retry", "cancelled", reason=reason, **metadata)
        # 空生成器本身不会让宿主进入终态；必须通知当前runner结束，禁止重放Agent。
        runner.request_stop()

    async def responses(self, event, runner, state):
        candidates = self.unique_candidates(
            runner.provider, getattr(runner, "fallback_providers", []))
        single = len(candidates) == 1
        budget = self.single_model_retries() if single else self.total_retries()
        if not getattr(runner.run_context, "messages", None):
            yield LLMResponse(role="err", completion_text="No messages remain for the LLM request.")
            return
        attempt = 0
        retrying = False
        while True:
            reason = self.stop_reason(event, runner, state, retrying=retrying)
            if reason:
                self.cancel(event, runner, state, reason)
                return
            candidate = candidates[attempt % len(candidates)]
            runner.provider = candidate
            self.plugin._reply_health().provider(event, candidate)
            started = self.clock()
            has_output, final, category, disposition, valid = (
                False, None, "empty_response", RETRY_THEN_ROTATE, False)
            previous_retries = runner.request_max_retries
            stream = None
            try:
                # 由本层统一预算；原生空输出循环被替换，SDK请求最多一次。
                runner.request_max_retries = 1
                stream = runner._iter_llm_responses(include_model=candidate is candidates[0])
                call_deadline = min(started + self.CALL_TIMEOUT, state["deadline"])
                # 主模型按配置等待首个有效输出；有内容后仍按原60秒预算收尾。
                first_output_deadline = min(
                    call_deadline, started + self.primary_first_output_timeout()
                ) if candidate is candidates[0] else call_deadline
                while True:
                    try:
                        # 超时仅包住取模型结果，不能覆盖yield后的工具/平台处理。
                        deadline = call_deadline if has_output else first_output_deadline
                        response = await asyncio.wait_for(
                            anext(stream), timeout=max(0, deadline - self.clock()))
                    except StopAsyncIteration:
                        break
                    else:
                        if getattr(response, "is_chunk", False):
                            # 空心跳不算回复，不能靠空片段延长主模型等待。
                            has_output = has_output or not self.missing(response, event)
                            yield response
                            continue
                        final = response
                        if self.missing(response, event):
                            # 外层 TurnOutput 收到结果时，空回可能已经耗尽轮换预算。
                            if (not has_output and event.get_extra("_livinghello_image_job")
                                    and not self.stop_reason(event, runner, state)):
                                from .guard_turn_output import recover_empty_image_turn
                                if recover_empty_image_turn(self.plugin, event, response):
                                    valid = True
                                    break
                            category, disposition = classify(
                                getattr(response, "completion_text", ""))
                            if (self.plugin._must_reply(event)
                                    and NO_REPLY_TOKEN in str(
                                        getattr(response, "completion_text", "") or "")):
                                category, disposition = (
                                    "empty_response", RETRY_THEN_ROTATE)
                            break
                        runner._sanitize_malformed_tool_calls(response)
                        valid = True
                        break
            except asyncio.CancelledError:
                self.cancel(event, runner, state, "agent_aborted")
                raise
            except Exception as exc:
                category, disposition = classify(exc)
            finally:
                runner.request_max_retries = previous_retries
                if stream is not None:
                    await stream.aclose()
            if valid:
                # 宿主收到最终结果会break；必须先还原预算、关闭provider生成器。
                state["state"] = "recovered" if state["retries"] or state["delayed"] else "completed"
                emit(event, "reply_retry", "success", calls=1, count=state["retries"])
                yield final
                return
            self.account(event, started)
            state.update(state="failed", category=category)
            emit(event, "reply_retry", "failed", calls=1, count=state["retries"], reason=category)
            if disposition == NOT_AN_ERROR:
                # 业务性取消不是故障：不重试、不告警，按主动静默收尾。
                self.cancel(event, runner, state, "no_reply")
                return
            if has_output:
                # 即使平台缓冲了片段也保守停止，不拼接重复的回复。
                break
            if disposition == FAIL_REPORT:
                # 无可用上游/程序缺陷：换候选没有意义，直接失败并上报。
                break
            retrying = True
            reason = self.stop_reason(event, runner, state, retrying=True)
            if reason:
                self.cancel(event, runner, state, reason)
                return
            if (category == "timeout" and candidate is candidates[0]
                    and len(candidates) > 1 and state["retries"] < budget):
                # 无输出超时直接轮到回退，不叠加退避；仍占一次共享重试额度。
                state["retries"] += 1
                attempt += 1
                continue
            if disposition == ROTATE_NOW_REPORT:
                # 认证/参数类错误重试不会变好：立即换候选，不占退避额度。
                await self.plugin._reply_health().failure(
                    "main_model", category, event=event)
                attempt += 1
                # 每个候选最多试一次，且总尝试不超过共享预算。
                if attempt >= len(candidates) or attempt > budget:
                    break
                continue
            if state["retries"] < budget:
                state["retries"] += 1
                delay = min(16, 2 ** (state["retries"] - 1)) + random.uniform(0, .25)
            else:
                # 预算用尽：只发一次失败通知，不再额外等一分钟补一次。
                # 总调用次数 = 首次 + budget，回退模型也共享这一个预算。
                if not state["delayed"]:
                    state.update(delayed=True, state="waiting")
                    notice_started = self.clock()
                    try:
                        await asyncio.wait_for(self.plugin._reply_health().notify(
                            event=event, fallback=True,
                            message="【LivingHello 回复兜底】\n主模型已重试"
                                    + str(budget) + "次仍失败："
                                    + ERROR_LABELS.get(category, category)
                                    + "。本轮不再重试。"), timeout=10)
                    except TimeoutError:
                        self.plugin._reply_health().notification = "send_unknown"
                    finally:
                        self.account(event, notice_started)
                break
            reason = await self.wait(event, runner, state, delay)
            if reason:
                self.cancel(event, runner, state, reason)
                return
            attempt += 1
        row = event.get_extra(KEY)
        if row:
            row["fault"] = ("main_model", category)
        if self.plugin._must_reply(event):
            # 闸门已放行：不要把重试失败交给宿主的 runner error 分支，
            # 否则后续受控回复会被原生错误清理掉。交给 on_agent_done 统一重试。
            yield LLMResponse(role="assistant", completion_text="")
            return
        yield final if final is not None and getattr(final, "role", "") == "err" else LLMResponse(
            role="err", completion_text="LivingHello: main model retries exhausted.")

    async def close(self):
        self.closed = True
        tasks = [task for task in self.tasks
                 if task is not asyncio.current_task() and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for runner, *_ in list(self.bindings.values()):
            self.release(runner)
