"""发送节奏与撤回保护。只包装当前事件，不修改平台或其他会话。"""
from __future__ import annotations

import asyncio
import copy
import sys
import math
import re
import time
import weakref
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass

from astrbot.api.message_components import At, Plain, Reply

try:
    from ..event_compat import set_extra as set_compat_extra
except ImportError:
    if __package__ and "." in __package__:
        raise
    from event_compat import set_extra as set_compat_extra
try:
    from ..observability.guard_request_trace import emit, TRACE_KEY
    from .guard_reply_health import KEY as HEALTH_KEY, send_accepted, substantive
    from .guard_reply_merge import remove_tool_step_texts
    from .guard_turn_output import LOCAL_REPLY, reply_body
except ImportError:
    from observability.guard_request_trace import emit, TRACE_KEY
    from reply.guard_reply_health import KEY as HEALTH_KEY, send_accepted, substantive
    from reply.guard_reply_merge import remove_tool_step_texts
    from reply.guard_turn_output import LOCAL_REPLY, reply_body
try:
    from .guard_thinking_filter import strip_thinking_chain
except ImportError:
    from reply.guard_thinking_filter import strip_thinking_chain

# 新键归 LivingHello；旧的 _at_guard_reply_owner 仅在发送时双写一版，
# 供回滚和旧消费者读取，下一版删除。
OWNER_KEY = "_livinghello_reply_owner"
RECALLED_KEY = "_livinghello_source_recalled"
ONEBOT_SEND_KEY = "_livinghello_onebot_send_message"
STREAM_SENT_TEXT = "_livinghello_stream_sent_text"


class _PrivateReceiptBot:
    def __init__(self, bot, target, text):
        self.bot, self.target, self.text = bot, target, text
        self.message_id = None

    def __getattr__(self, name):
        return getattr(self.bot, name)

    async def send_private_msg(self, *, user_id, message, **kwargs):
        result = await self.bot.send_private_msg(user_id=user_id, message=message, **kwargs)
        text = "".join(str(seg.get("data", {}).get("text", "")) for seg in message
                       if seg.get("type") == "text").strip()
        if user_id == self.target and text == self.text and isinstance(result, Mapping):
            message_id = result.get("message_id")
            # OneBot QQ IDs can be signed. Empty, zero and boolean values are not receipts.
            if type(message_id) is int and message_id != 0:
                self.message_id = str(message_id)
            elif (type(message_id) is str and re.fullmatch(r"-?[0-9]{1,20}", message_id)
                  and int(message_id) != 0):
                self.message_id = message_id
        return result


@dataclass
class RecallRecord:
    created: float
    recalled: asyncio.Event
    batch: object = None

    def __getitem__(self, key):
        return getattr(self, key)


def number(config, key, default, low, high):
    try:
        value = float(config.get(key, default))
        if not math.isfinite(value):
            return default
        return max(low, min(high, value))
    except (TypeError, ValueError, OverflowError):
        return default


def enabled(config, key):
    return config.get(key, False) is True


class ReplyDelivery:
    TTL = 3600.0
    CAPACITY = 4096

    def __init__(self, config, logger, *, on_stream_sent=None):
        self.config = config
        self.logger = logger
        self.on_stream_sent = on_stream_sent
        # key=(完整会话, 平台原消息ID)，notice中的随机事件ID不能用于取消。
        self.records = OrderedDict()
        # 容量清理仅清理索引；仍被事件持有的记录继续接收撤回，不漏取消。
        self.active_records = weakref.WeakValueDictionary()
        self.tasks = set()
        self.closed = False

    @staticmethod
    def raw(event):
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        return raw if isinstance(raw, Mapping) else {}

    def key(self, event, message_id=None):
        if message_id is None:
            message_id = getattr(getattr(event, "message_obj", None), "message_id", "")
        scope = str(getattr(event, "unified_msg_origin", "") or "")
        mid = str(message_id or "").strip()
        return (scope, mid) if scope and mid and mid not in {"0", "None", "null"} else None

    def _record(self, key):
        now = time.monotonic()
        while self.records:
            first, row = next(iter(self.records.items()))
            if now - row["created"] <= self.TTL:
                break
            self.records.pop(first)
        if key not in self.records:
            row = self.active_records.get(key)
            self.records[key] = row if row is not None else RecallRecord(now, asyncio.Event())
            self.active_records[key] = self.records[key]
        while len(self.records) > self.CAPACITY:
            self.records.popitem(last=False)
        return self.records[key]

    def notice(self, event):
        raw = self.raw(event)
        if raw.get("post_type") != "notice" or raw.get("notice_type") not in {
            "group_recall", "friend_recall",
        }:
            return False
        if not self.recall_enabled(event, raw.get("notice_type") == "group_recall"):
            # 通知始终停止，不把撤回通知送入人格或主模型。
            event.stop_event()
            return True
        key = self.key(event, raw.get("message_id"))
        if key:
            row = self.active_records.get(key)
            # 只认监听后且安静期截止前的撤回，不让生成/打字延迟延长保护。
            if row and row.batch is not None and row.batch.clock() < row.batch.deadline:
                row["recalled"].set()
        # 撤回通知不是一条新用户消息，不交给人格/记忆/主模型。
        event.stop_event()
        return True

    def recall_enabled(self, event, group=None):
        group = bool(event.get_group_id()) if group is None else group
        return enabled(self.config, "reply_recall_group" if group else "reply_recall_private")

    def owns_expression(self):
        return self.config.get("expression_takeover_enabled", True) is True

    def recalled(self, event):
        if event.get_extra(RECALLED_KEY, False):
            return True
        # 合并输入的任意原消息撤回，都必须取消整个尚未发送的回复。
        for source in (event, *event.get_extra("_livinghello_fragment_sources", ())):
            row = source.get_extra("_livinghello_recall_record")
            if source.get_extra(RECALLED_KEY, False) or (row and row["recalled"].is_set()):
                event.set_extra(RECALLED_KEY, True)
                return True
        return False

    def block(self, event):
        emit(event, "delivery", "cancelled", reason="message_recalled")
        service = event.get_extra(TRACE_KEY)
        if service:
            service.finish(event, "cancelled", "message_recalled")
        event.set_extra(RECALLED_KEY, True)
        set_compat_extra(event, "_livinghello_delivery_blocked", "message_recalled")
        result = event.get_result()
        if result is not None:
            result.chain = []
            if hasattr(result, "async_stream"):
                result.async_stream = None
        event.stop_event()

    async def pause(self, event, seconds):
        if self.closed:
            raise asyncio.CancelledError
        if not self.policy_allows(event):
            return False
        if self.recalled(event):
            self.block(event)
            return False
        if seconds > 0:
            rows = [source.get_extra("_livinghello_recall_record") for source in
                    (event, *event.get_extra("_livinghello_fragment_sources", ()))]
            waits = [asyncio.create_task(row["recalled"].wait()) for row in rows if row]
            if waits:
                try:
                    await asyncio.wait(waits, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in waits:
                        task.cancel()
                    await asyncio.gather(*waits, return_exceptions=True)
            else:
                await asyncio.sleep(seconds)
        if self.closed:
            raise asyncio.CancelledError
        if not self.policy_allows(event):
            return False
        if self.recalled(event):
            self.block(event)
            return False
        return True

    @staticmethod
    def policy_allows(event):
        checker = event.get_extra("_livinghello_policy_send_check")
        reason = checker() if callable(checker) else ""
        if not reason:
            return True
        set_compat_extra(event, "_livinghello_delivery_blocked", reason)
        result = event.get_result()
        if result is not None:
            result.chain = []
            if hasattr(result, "async_stream"):
                result.async_stream = None
        event.stop_event()
        emit(event, "delivery", "cancelled", reason=reason)
        return False

    async def prepare(self, event):
        if self.notice(event):
            return False
        if self.raw(event).get("post_type") == "notice":
            return True
        if event.get_extra("_livinghello_received_at") is None:
            event.set_extra("_livinghello_received_at", time.monotonic())
        if event.get_extra("_livinghello_delivery_prepared", False):
            return not self.recalled(event)
        recall = self.recall_enabled(event)
        style = self.owns_expression()
        segments = getattr(self, "segments", None)
        segmenting = bool(segments and segments.active(event))
        if not recall and not style and not segmenting:
            return True
        event.set_extra("_livinghello_delivery_prepared", True)
        if recall and (key := self.key(event)):
            row = self._record(key)
            row.batch = getattr(event.get_extra("_livinghello_fragment_ticket"), "batch", None)
            event.set_extra("_livinghello_recall_record", row)
        event.set_extra("_livinghello_expression_received", time.monotonic())
        # 直接event.send只复核撤回；主模型最终输出才执行表达计划。
        if self.patch(event) and style:
            event.set_extra(OWNER_KEY, "livinghello")
            # 下一版删除：兼容旧回复所有权键。
            event.set_extra("_at_guard_reply_owner", "at_guard")
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            return await self.pause(event, 0)
        finally:
            self.tasks.discard(task)

    @staticmethod
    def derive(message, chain):
        derive = getattr(message, "derive", None)
        if callable(derive):
            return derive(list(chain))
        result = copy.copy(message)
        result.chain = list(chain)
        return result

    def typing_seconds(self, chain, event=None):
        # 速度 0 即关闭模拟；不再单独维护开关，避免「开关开着但速度 0」的歧义。
        speed = number(self.config, "reply_typing_chars_per_second", 0, 0, 20)
        if speed <= 0 or not self.owns_expression():
            return 0.0
        text = "".join(c.text for c in chain if isinstance(c, Plain))
        chars = len(re.sub(r"\s", "", text))
        return chars / speed

    async def typing_pause(self, event, seconds):
        started = time.monotonic()
        previous = event.get_extra("_livinghello_typing_seconds", 0)
        event.set_extra("_livinghello_typing_started", started)
        emit(event, "typing", "running" if seconds else "disabled")
        try:
            return await self.pause(event, seconds)
        finally:
            event.set_extra("_livinghello_typing_seconds", previous + max(0, time.monotonic() - started))
            event.set_extra("_livinghello_typing_started", None)
            emit(event, "typing", "cancelled" if self.recalled(event) else "success" if seconds else "disabled",
                 ms=round((time.monotonic() - started) * 1000, 2))

    def arm(self, event, result, *, streaming=False):
        """登记结果身份；派生链继承局部标记，宿主可自由创建Plain或转换媒体。"""
        if event.get_extra(OWNER_KEY) != "livinghello" or not (
                streaming or getattr(result, "is_llm_result", lambda: False)()):
            return
        if event.get_extra("_livinghello_delivery_plan"):
            return
        original_derive = getattr(result, "derive", None)
        if not callable(original_derive):
            # 未知宿主保留原生完整结果，不认领旧全文或吞正文。
            return
        token = object()
        try:
            def owned_derive(chain=None):
                message = original_derive(chain)
                message._livinghello_delivery_token = token
                return message
            result.derive = owned_derive
            result._livinghello_delivery_token = token
        except (AttributeError, TypeError):
            self.logger.warning("[LivingHello] 当前结果不能登记发送策略，保留原生回复")
            return
        set_compat_extra(event, "_livinghello_delivery_plan", {
            "token": token, "semantic_headers": {
                id(c): c for c in result.chain or [] if isinstance(c, (Reply, At))},
            "attempted": {}, "header_sent": False, "body_sent": False, "failed": False,
        })
        event.set_extra("_livinghello_actual_sent", False)
        event.set_extra("_livinghello_sent_has_content", False)
        event.set_extra("_livinghello_sent_text", "")

    @staticmethod
    def _native_onebot_sender(event, original):
        if (getattr(event, "get_platform_name", lambda: "")() != "aiocqhttp"
                or event.get_group_id()):
            return None
        try:
            from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
        except ImportError:
            return None
        method = getattr(event, "send_message", None)
        target = str(event.get_sender_id() or "")
        if (type(event) is AiocqhttpMessageEvent
                and getattr(original, "__func__", None) is AiocqhttpMessageEvent.send
                and "send_message" not in vars(event)
                and method == AiocqhttpMessageEvent.send_message
                and target.isascii() and target.isdecimal()
                and callable(getattr(event.bot, "send_private_msg", None))):
            return method
        return None

    @staticmethod
    def has_onebot_receipts(event):
        method = event.get_extra(ONEBOT_SEND_KEY)
        return bool(event.get_extra("_livinghello_send_patched") and method
                    and method == getattr(event, "send_message", None))

    async def _send_packet(self, event, original, identity, packet, *args, **kwargs):
        local = event.get_extra(LOCAL_REPLY)
        health = event.get_extra(HEALTH_KEY)
        if (not local or not health or not local["rendered"]
                or getattr(identity, "_livinghello_reply_token", None) is not health["token"]
                or reply_body(identity.chain) != local["rendered"]):
            return await original(packet, *args, **kwargs)
        # Owned packets may have another punctuation pass before serialization.
        text = reply_body(packet.chain)
        if not text:
            return await original(packet, *args, **kwargs)
        native_send_message = event.get_extra(ONEBOT_SEND_KEY)
        if not self.has_onebot_receipts(event):
            return False
        proxy = _PrivateReceiptBot(event.bot, int(event.get_sender_id()), text)
        owner = asyncio.current_task()

        async def observe(*send_args, **send_kwargs):
            if asyncio.current_task() is owner and send_kwargs.get("message_chain") is packet:
                send_kwargs["bot"] = proxy
            return await native_send_message(*send_args, **send_kwargs)

        # Native event.send discards the action result. Observe this one packet's action,
        # including when the adapter sends successfully while returning None to its caller.
        event.send_message = observe
        try:
            result = await original(packet, *args, **kwargs)
        finally:
            if getattr(event, "send_message", None) is observe:
                del event.send_message
        if proxy.message_id is None or not send_accepted(result):
            return False
        local["receipt"] = proxy.message_id
        emit(event, "turn_output", "success", reason="onebot_text_confirmed")
        return result

    def patch(self, event):
        if event.get_extra("_livinghello_send_patched", False):
            return True
        original = getattr(event, "send", None)
        if not callable(original):
            return False
        onebot_sender = self._native_onebot_sender(event, original)
        # 事件局部锁也挡住同一回复的并行发送，不产生全局群聊锁。
        lock = asyncio.Lock()

        async def wrapped(message, *args, _buffered_stream_packet=False, **kwargs):
            task = asyncio.current_task()
            self.tasks.add(task)
            try:
                async with lock:
                    if not await self.pause(event, 0):
                        return
                    health = event.get_extra(HEALTH_KEY)
                    if health:
                        # 原生内部Agent在except里直接event.send，自定义错误文案也须拦截。
                        caller_frame = sys._getframe(1)
                        caller = caller_frame.f_code.co_filename.replace("\\", "/")
                        native_error = (sys.exc_info()[1] if caller.endswith(
                            "/agent_sub_stages/internal.py") else None)
                        if native_error is not None:
                            runner = caller_frame.f_locals.get("agent_runner")
                            failed_provider = getattr(runner, "provider", None)
                            if failed_provider is not None:
                                health["service"].provider(event, failed_provider)
                                health["provider_evidence"] = "native_error_runner"
                        del caller_frame
                        if await health["service"].suppress_native_error(
                                event, message, native_exception=native_error):
                            return
                    plan = event.get_extra("_livinghello_delivery_plan")
                    incoming = getattr(message, "chain", []) or []
                    belongs = bool(plan and getattr(message, "_livinghello_delivery_token", None)
                                   is plan["token"])
                    if not belongs:
                        identity = message
                        expression = getattr(self, "expression", None)
                        if expression and event.get_extra(OWNER_KEY) == "livinghello":
                            # 失败提示等原生直发也可能带引用；只移除私聊当前消息头。
                            chain = expression.private_headers(event, incoming)
                            if chain != list(incoming):
                                message = self.derive(message, chain)
                                incoming = chain
                        if incoming:
                            event.set_extra("_livinghello_any_send_attempted", True)
                        try:
                            sent = await self._send_packet(event, original, identity, message, *args, **kwargs)
                        except BaseException as exc:
                            self.health_sent(event, message, False)
                            self.trace_failure(event, exc)
                            raise
                        if not send_accepted(sent):
                            self.health_sent(event, message, False)
                            self.trace_failure(event, RuntimeError("negative_send_receipt"))
                            return sent
                        self.health_sent(event, message, True)
                        self.trace_sent(event, incoming, "direct")
                        if not plan or _buffered_stream_packet:
                            await self.note_sent(event, incoming, streaming=_buffered_stream_packet)
                        return sent
                    if plan["failed"]:
                        return
                    # 记录实际发送组件（保留强引用防止ID复用）；重复包只消费未尝试正文。
                    body = [c for c in incoming if not isinstance(c, (Reply, At))]
                    pending = [c for c in body if id(c) not in plan["attempted"]]
                    if not pending:
                        return
                    pending_ids = {id(c) for c in pending}
                    chain = [c for c in incoming if isinstance(c, (Reply, At)) or id(c) in pending_ids]
                    plan["attempted"].update({id(c): c for c in pending})
                    event.set_extra("_livinghello_any_send_attempted", True)
                    expression = getattr(self, "expression", None)
                    checker = event.get_extra("_livinghello_send_check")
                    reason = checker() if callable(checker) else ""
                    if reason:
                        emit(event, "delivery", "cancelled", reason=reason)
                        service = event.get_extra(TRACE_KEY)
                        if service:
                            service.finish(event, "cancelled", reason)
                        set_compat_extra(event, "_livinghello_delivery_blocked", reason)
                        plan["failed"] = True
                        return
                    # 首泡立即发出，先让用户看到内容；后续气泡再按打字速度模拟节奏。
                    typing = 0.0 if not plan.get("body_sent") else self.typing_seconds(pending, event)
                    if not await self.typing_pause(event, typing):
                        plan["failed"] = True
                        return
                    reason = checker() if callable(checker) else ""
                    if reason:
                        emit(event, "delivery", "cancelled", reason=reason)
                        service = event.get_extra(TRACE_KEY)
                        if service:
                            service.finish(event, "cancelled", reason)
                        set_compat_extra(event, "_livinghello_delivery_blocked", reason)
                        plan["failed"] = True
                        return
                    if expression:
                        chain = expression.before_send(event, chain, plan)
                    try:
                        sent = await self._send_packet(
                            event, original, message, self.derive(message, chain), *args, **kwargs)
                    except BaseException as exc:
                        plan["failed"] = True
                        self.health_sent(event, message, False)
                        self.trace_failure(event, exc)
                        raise
                    if not send_accepted(sent):
                        plan["failed"] = True
                        self.health_sent(event, message, False)
                        self.trace_failure(event, RuntimeError("negative_send_receipt"))
                        return sent
                    self.health_sent(event, message, True)
                    self.trace_sent(event, chain, "reply_packet")
                    if any(not isinstance(c, (Reply, At)) and type(c).__name__ != "Record"
                           for c in chain):
                        plan["header_sent"] = True
                    await self.note_sent(event, chain, streaming=_buffered_stream_packet)
                    plan["body_sent"] = True
                    return sent
            finally:
                self.tasks.discard(task)

        try:
            event.send = wrapped
            event.set_extra("_livinghello_send_patched", True)
            if onebot_sender is not None:
                event.set_extra(ONEBOT_SEND_KEY, onebot_sender)
        except (AttributeError, TypeError):
            self.logger.warning("[LivingHello] 当前事件无法包装发送，表达保留宿主行为")
            return False

        original_streaming = getattr(event, "send_streaming", None)
        if callable(original_streaming):
            async def buffered_stream(stream, *args, **kwargs):
                # 开启接管/撤回保护时等待生成完成，避免边生成边发送越过撤回检查。
                task = asyncio.current_task()
                self.tasks.add(task)
                try:
                    if event.get_extra("_livinghello_stream_consumed", False):
                        return
                    event.set_extra("_livinghello_stream_consumed", True)
                    chain, template = [], None
                    async for chunk in stream:
                        if not await self.pause(event, 0):
                            return
                        if getattr(chunk, "type", "") in {"break", "reasoning", "tool_call", "agent_stats"}:
                            continue
                        template = chunk
                        chain.extend(getattr(chunk, "chain", []) or [])
                    if template is None or not chain:
                        return
                    full = self.derive(template, chain)
                    # 流式 delta.content 里的思考段不会被 core 剥离，
                    # 必须在合并成整段后、切段之前清掉，否则会被切成多条气泡发出。
                    try:
                        merged = list(getattr(full, 'chain', None) or [])
                        before_len = sum(len(c.text) for c in merged
                                        if isinstance(c, Plain))
                        if strip_thinking_chain(merged):
                            full.chain = merged
                            after_len = sum(len(c.text) for c in merged
                                           if isinstance(c, Plain))
                            emit(event, 'thinking_filter', 'success',
                                 removed=before_len - after_len)
                            if not full.chain:
                                return
                    except Exception as exc:
                        self.logger.warning(
                            '[LivingHello] thinking 清洗失败: %r', exc)
                    health_row = event.get_extra(HEALTH_KEY)
                    if health_row and health_row["model_done"]:
                        # 生成器完全耗尽之后才认领；工具直接发送不继承该标记。
                        full._livinghello_reply_token = health_row["token"]
                    if (event.get_extra(OWNER_KEY) == "livinghello"
                            or event.get_extra("_livinghello_reply_approved")):
                        removed = remove_tool_step_texts(
                            full.chain, event.get_extra("_livinghello_tool_step_texts"))
                        if removed:
                            emit(event, "turn_output", "success", reason="tool_step_text_removed",
                                 source="stream", removed=removed)
                        if not full.chain:
                            return
                        expression = getattr(self, "expression", None)
                        if expression:
                            expression.clean_chain(full, event)
                        if not full.chain:
                            return
                        plan = event.get_extra("_livinghello_delivery_plan")
                        if plan is None:
                            self.arm(event, full, streaming=True)
                            plan = event.get_extra("_livinghello_delivery_plan")
                        if plan:
                            full._livinghello_delivery_token = plan["token"]
                    if health_row and health_row["model_done"]:
                        health_row["service"].arm(event, full, streaming=True)
                    segments = getattr(self, "segments", None)
                    packets = segments.stream_packets(event, full) if segments else [full]
                    for packet in packets:
                        await wrapped(packet, _buffered_stream_packet=True)
                finally:
                    self.tasks.discard(task)
            event.send_streaming = buffered_stream
        return True

    @staticmethod
    def health_sent(event, message, accepted):
        row = event.get_extra(HEALTH_KEY)
        if row:
            row["service"].sent(event, message, accepted)

    async def note_sent(self, event, chain, *, streaming=False):
        if not chain:
            return
        event.set_extra("_livinghello_actual_sent", True)
        event.set_extra("_livinghello_sent_has_content", True)
        text = "".join(c.text for c in chain if isinstance(c, Plain))
        previous = event.get_extra("_livinghello_sent_text", "")
        event.set_extra("_livinghello_sent_text", previous + text)
        if streaming and self.on_stream_sent:
            stream_text = event.get_extra(STREAM_SENT_TEXT, "") + text
            event.set_extra(STREAM_SENT_TEXT, stream_text)
            if substantive(chain):
                self.on_stream_sent(event)

    @staticmethod
    def trace_sent(event, chain, source):
        if not chain:
            return
        service = event.get_extra(TRACE_KEY)
        if service:
            service.increment(event, "sent_packets")
        if source == "reply_packet" and event.get_extra("_livinghello_agent_done"):
            event.set_extra("_livinghello_final_packet_sent", True)
        emit(event, "send", "success", source=source, types=[type(c).__name__ for c in chain])
        # 原生转换只能证明已发送此组件，不据此推造TTS/文本转图内部执行。
        if any(type(c).__name__ == "Record" for c in chain):
            emit(event, "native_tts", "success", reason="record_sent")
        if any(type(c).__name__ == "Image" for c in chain):
            emit(event, "native_text_image", "uncollected", reason="image_origin_not_proven")

    @staticmethod
    def trace_failure(event, exc):
        state = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        emit(event, "send", state, error_type=type(exc).__name__)
        service = event.get_extra(TRACE_KEY)
        if service:
            service.finish(event, state, "send_exception")

    async def close(self):
        self.closed = True
        tasks = [t for t in self.tasks if t is not asyncio.current_task() and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.records.clear()
        self.active_records.clear()
