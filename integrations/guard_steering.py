"""把宿主的会话级 steering 收紧为同 owner、同碎片窗口内才允许。

底座 ``try_capture_follow_up()`` 只看会话有没有活动轮次，不看发送者；
任何新消息都会走 ``turn.steer()`` 置 ``_steering_signal``，让主模型抛
``_ModelInterruptedBySteering`` 重来。LH 在这里包住当前 turn 的 ``steer``：
不满足条件直接返回 ``None``，宿主就会把这条消息排成独立轮次，不再打断。

普通碎片批不按发送者分，owner 是封批的最后一条消息发送者；明确呼叫批的
owner 在登记时写入 ``_livinghello_fragment_owner_sender``，这里统一以该
extra 为准（见 main.py 的 coalesce_message_fragments）。
"""
from __future__ import annotations

import time

try:
    from ..observability.guard_request_trace import emit
except ImportError:  # 兼容单文件调试入口
    from observability.guard_request_trace import emit

DEFAULT_WINDOW = 3.0
BOUND_KEY = "_livinghello_steering_bound"
REASON_KEY = "_livinghello_steer_reason"


def _getter(event, name):
    getter = getattr(event, "get_extra", None)
    if not callable(getter):
        return None
    try:
        return getter(name)
    except Exception:
        return None


def _sender(event):
    getter = getattr(event, "get_sender_id", None)
    try:
        return str(getter() or "") if callable(getter) else ""
    except Exception:
        return ""


def _owner(plugin, event):
    resolver = getattr(plugin, "_turn_owner_sender", None)
    if callable(resolver):
        try:
            return str(resolver(event) or "")
        except Exception:
            pass
    return str(_getter(event, "_livinghello_fragment_owner_sender") or _sender(event) or "")


def _window(plugin):
    engine = getattr(plugin, "engine", None)
    getter = getattr(engine, "fragment_wait", None)
    try:
        value = getter() if callable(getter) else DEFAULT_WINDOW
    except Exception:
        value = DEFAULT_WINDOW
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return DEFAULT_WINDOW


def _received(event):
    value = _getter(event, "_livinghello_received_at")
    return float(value) if isinstance(value, (int, float)) else None


def decision(plugin, active_event, incoming):
    """返回 ``(是否允许打断, 原因)``；只做判断，不碰 turn。"""
    if active_event is None or incoming is None:
        return False, "missing_event"
    if incoming is active_event:
        return False, "same_event"
    if _getter(incoming, "_livinghello_group_request") is not None:
        # Explicit plugin prompts must pass their own gate/persona preparation;
        # capturing them as plain steering would bypass that request boundary.
        return False, "group_request_requires_admission"
    if _getter(active_event, "_livinghello_private_group_turn") is not None:
        # A raw follow-up bypasses waiting/request hooks. Under member blocks it
        # must take its own admission path, including quote and history checks.
        return False, "private_group_requires_admission"
    owner = _owner(plugin, active_event)
    sender = _sender(incoming)
    if not owner or not sender or sender != owner:
        return False, "sender_mismatch"
    window = _window(plugin)
    if window <= 0:
        return False, "window_disabled"
    anchor = _received(active_event)
    if anchor is None:
        return False, "window_missing"
    now = _received(incoming)
    if now is None:
        now = time.monotonic()
    age = now - anchor
    if age < 0 or age > window:
        return False, "outside_window"
    return True, "same_owner_in_window"


def bind_current(event, run_context, plugin):
    """给当前主轮次的 ``turn.steer`` 包上发送者/时间窗判断。"""
    context = getattr(run_context, "context", None)
    if getattr(context, "is_subagent", False):
        return False
    runtime = getattr(context, "_runtime", None)
    resolver = getattr(runtime, "active_turn", None)
    turn = (resolver(getattr(event, "unified_msg_origin", ""))
            if callable(resolver) else None)
    if turn is None:
        turn = getattr(context, "_output_turn", None)
    if turn is None or not callable(getattr(turn, "steer", None)):
        return False
    active_event = getattr(getattr(turn, "input", None), "event", None)
    if active_event is None:
        return False
    original = turn.steer
    if getattr(original, BOUND_KEY, False):
        return True

    def steer(input):
        incoming = getattr(input, "event", None)
        allowed, reason = decision(plugin, active_event, incoming)
        receipt = original(input) if allowed else None
        if allowed and receipt is None:
            reason = "host_rejected"
        setter = getattr(incoming, "set_extra", None)
        if callable(setter):
            # 落选消息会成为独立轮次；保留真实到达时间，避免后续按迟到计算有效期。
            if _getter(incoming, "_livinghello_received_at") is None:
                setter("_livinghello_received_at", time.monotonic())
            setter(REASON_KEY, reason)
        emit(incoming, "steering",
             "success" if receipt is not None else "skipped", reason=reason)
        return receipt

    setattr(steer, BOUND_KEY, True)
    turn.steer = steer
    return True
