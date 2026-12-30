"""主模型空回/仅思考时的本地重试；与 LivingEmotion 睡眠补看（catch-up）无关。"""
from __future__ import annotations

import asyncio
import time

from astrbot.api.event import MessageChain
from astrbot.core.agent.message import TextPart

try:
    from ..observability.guard_request_trace import emit
    from .guard_reply_health import NO_REPLY_TOKEN
except ImportError:
    from observability.guard_request_trace import emit
    from reply.guard_reply_health import NO_REPLY_TOKEN

KEY = "_livinghello_reasoning_retry"
REQUEST_KEY = "_livinghello_provider_request"
DEFAULT_PROVIDER = "deepseek/deepseek-flash-quiet"
DEFAULT_TIMEOUT = 120
# 这些原因来自「后续消息顶替」：空回重试仍要执行，是否投递交给原有水位/去重。
SUPERSEDE_REASONS = {"superseded_by_new_message", "new_message"}


class ReasoningRetry:
    def __init__(self, plugin):
        self.plugin = plugin
        self.config = plugin.config

    def enabled(self):
        return self.config.get("reasoning_retry_enabled", True) is True

    def provider_id(self):
        value = self.config.get("reasoning_retry_provider_id", DEFAULT_PROVIDER)
        return str(value or DEFAULT_PROVIDER).strip() or DEFAULT_PROVIDER

    def timeout(self):
        try:
            value = float(self.config.get("reasoning_retry_timeout_seconds", DEFAULT_TIMEOUT))
        except (TypeError, ValueError):
            value = DEFAULT_TIMEOUT
        return max(10.0, min(300.0, value))

    def configured_fallback_ids(self):
        """空回重试主模型失败后的后备；留空时复用 AstrBot 原生回退模型列表。"""
        value = self.config.get("reasoning_retry_fallback_provider_id", "")
        raw = value if isinstance(value, (list, tuple)) else [value]
        ids = [str(item or "").strip() for item in raw]
        ids = [item for item in ids if item]
        return ids or self._native_fallback_ids()

    def _native_fallback_ids(self):
        """只读宿主原生「回退模型」配置，不修改宿主设置。"""
        try:
            try:
                from ..integrations.guard_native_settings import FIELDS, get_native_value
            except ImportError:
                from integrations.guard_native_settings import FIELDS, get_native_value
            context = getattr(self.plugin, "context", None)
            getter = getattr(context, "get_config", None)
            config = getter() if callable(getter) else {}
            value = get_native_value(config or {}, FIELDS["fallback_provider_ids"][0])
        except Exception:
            return []
        if not isinstance(value, (list, tuple)):
            return []
        return [str(item).strip() for item in value if str(item).strip()]

    def candidate_ids(self):
        # 主重试模型只试一次；后备按配置顺序去重，避免同一个模型重复付费。
        return list(dict.fromkeys(
            item for item in [self.provider_id(), *self.configured_fallback_ids()] if item))

    @staticmethod
    def needs_retry(response, event=None):
        """有思考、无正文时做空回重试；闸门已放行时空正文/NO_REPLY/错误角色也要重试。"""
        if response is None:
            return False
        text = str(getattr(response, "completion_text", "") or "").strip()
        reasoning = str(getattr(response, "reasoning_content", "") or "").strip()
        tools = bool(getattr(response, "tools_call_name", None)
                     or getattr(response, "tools_call_ids", None))
        chain = getattr(getattr(response, "result_chain", None), "chain", None)
        chain_visible = False
        for component in chain or ():
            part = getattr(component, "text", None)
            if part is None or str(part).replace(NO_REPLY_TOKEN, "").strip():
                chain_visible = True
                break
        if event is not None and event.get_extra("_livinghello_gate_authority") is True:
            if chain_visible:
                return False
            if event.get_extra("_livinghello_forced_reply"):
                return True
            if not tools and (not text or NO_REPLY_TOKEN in text):
                return True
            if str(getattr(response, "role", "") or "") == "err":
                return True
        return not text and bool(reasoning)

    def _provider(self, provider_id=None):
        try:
            return self.plugin.context.get_provider_by_id(provider_id or self.provider_id())
        except Exception:
            return None

    def _skip_reason(self, event):
        if self.plugin._delivery().recalled(event):
            return "recalled"
        blocked = str(event.get_extra("_livinghello_delivery_blocked") or "")
        superseded = bool(event.get_extra("_livinghello_superseded")) or (
            blocked in SUPERSEDE_REASONS)
        # 被后续消息顶替也要重试；其余阻断（撤回/策略/主动静默）不再调用模型。
        if blocked and not superseded:
            return "blocked"
        if self.plugin._policy_send_reason(event):
            return "policy"
        return ""

    @staticmethod
    def _payload(request):
        """复用原请求的上下文与临时块，但不重放工具调用结果之外的行为。"""
        payload = {
            "prompt": str(getattr(request, "prompt", "") or ""),
            "contexts": list(getattr(request, "contexts", None) or []),
            "system_prompt": getattr(request, "system_prompt", None),
            "request_max_retries": 1,
        }
        for name in ("image_urls", "audio_urls", "extra_user_content_parts"):
            found = getattr(request, name, None)
            if found:
                payload[name] = list(found)
        tool = getattr(request, "func_tool", None)
        if tool is not None:
            payload["func_tool"] = tool
        return payload

    @staticmethod
    def _repair_history(run_context, text):
        """宿主已先写入只含思考的assistant消息，补上正文避免下一轮回放空回复。"""
        try:
            messages = list(getattr(run_context, "messages", None) or [])
            if not messages:
                return
            last = messages[-1]
            content = getattr(last, "content", None)
            if getattr(last, "role", "") != "assistant" or not isinstance(content, list):
                return
            for part in content:
                kind = getattr(part, "type", "") or (
                    "text" if isinstance(part, TextPart) else "")
                if kind == "text" and str(getattr(part, "text", "") or "").strip():
                    return
            content.append(TextPart(text=text))
        except (AttributeError, TypeError):
            pass

    async def _attempt(self, provider, payload, timeout, *, reject_no_reply=False):
        """返回 (正文, 思考, 失败原因, 耗时)；正文为空也按失败处理。"""
        started = time.monotonic()
        try:
            retry = await asyncio.wait_for(provider.text_chat(**payload), timeout)
        except asyncio.TimeoutError:
            return "", None, "timeout", int((time.monotonic() - started) * 1000)
        except Exception as exc:  # noqa: BLE001 - 后备模型继续尝试
            return "", None, type(exc).__name__, int((time.monotonic() - started) * 1000)
        elapsed = int((time.monotonic() - started) * 1000)
        text = str(getattr(retry, "completion_text", "") or "").strip()
        reasoning = getattr(retry, "reasoning_content", None)
        if not text:
            return "", reasoning, "empty_response", elapsed
        if reject_no_reply and NO_REPLY_TOKEN in text:
            return "", reasoning, "no_reply", elapsed
        return text, reasoning, "", elapsed

    async def recover(self, event, run_context, response):
        """返回是否真的补到正文；任何异常都保留原响应，不覆盖宿主失败处理。"""
        if not self.enabled() or response is None or event.get_extra(KEY):
            return False
        if not self.needs_retry(response, event):
            return False
        must_reply = event.get_extra("_livinghello_gate_authority") is True
        request = event.get_extra(REQUEST_KEY)
        if request is None:
            return False
        reason = self._skip_reason(event)
        if reason:
            event.set_extra(KEY, "skipped")
            emit(event, "main_model_retry", "skipped", reason=reason)
            return False
        event.set_extra(KEY, "started")
        base_payload = self._payload(request)
        attempts = []
        for provider_id in self.candidate_ids():
            provider = self._provider(provider_id)
            if provider is None:
                attempts.append({"provider": provider_id, "status": "provider_missing"})
                continue
            payload = dict(base_payload)
            payload["contexts"] = list(base_payload["contexts"])
            group_requests = getattr(self.plugin, "group_requests", None)
            if group_requests is not None:
                try:
                    payload["contexts"] = group_requests.retry_contexts(
                        event, request, payload["contexts"])
                except Exception:
                    # This is an authorization boundary, not a best-effort
                    # history optimization: never fall back to unchecked input.
                    event.set_extra(KEY, "skipped")
                    emit(event, "main_model_retry", "skipped", reason="group_history_changed")
                    return False
            history_view = getattr(self.plugin, "history_view", None)
            if history_view is not None:
                try:
                    try:
                        from ..input.guard_history_view import supports_search_reader
                    except ImportError:
                        from input.guard_history_view import supports_search_reader
                    payload["contexts"] = history_view.for_provider(
                        event, payload["contexts"],
                        search_available=supports_search_reader(provider))
                except Exception:
                    pass
            text, reasoning, failure, elapsed = await self._attempt(
                provider, payload, self.timeout(), reject_no_reply=must_reply)
            if not text:
                attempts.append({"provider": provider_id, "status": failure or "empty_response",
                                 "ms": elapsed})
                emit(event, "main_model_retry", "failed",
                     reason=failure or "empty_response", error_type=failure or "EmptyResponse",
                     model=provider_id, ms=elapsed)
                continue
            response.completion_text = text
            response.role = "assistant"
            # 最终结果聚合器优先读 result_chain；重试正文也要能真正投递。
            try:
                if not getattr(response, "result_chain", None):
                    response.result_chain = MessageChain().message(text)
            except Exception:
                pass
            if not getattr(response, "reasoning_content", None) and reasoning:
                response.reasoning_content = reasoning
            self._repair_history(run_context, text)
            state = "recovered" if provider_id == self.provider_id() else "recovered_fallback"
            event.set_extra(KEY, state)
            emit(event, "main_model_retry", "success", ms=elapsed, model=provider_id,
                 fallback=state == "recovered_fallback", attempts=attempts)
            return True
        statuses = {str(item.get("status") or "") for item in attempts}
        state = ("provider_missing" if statuses == {"provider_missing"} else
                 "timeout" if statuses == {"timeout"} else
                 "empty" if statuses == {"empty_response"} else "failed")
        event.set_extra(KEY, state)
        error_type = next((str(item.get("status") or "") for item in attempts
                           if str(item.get("status") or "") not in {
                               "", "empty_response", "provider_missing"}), "AllProvidersFailed")
        emit(event, "main_model_retry", "failed", reason="all_providers_failed",
             error_type=error_type, attempts=attempts)
        return False
