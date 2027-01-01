"""受控失败类别与说明；不把上游正文、地址或密钥交给用户/模型。"""
from __future__ import annotations

import asyncio
import json
import re

try:
    from ..reply.guard_native_reply import NativeReplyError
except ImportError:
    from reply.guard_native_reply import NativeReplyError


class ImageRequestError(NativeReplyError):
    def __init__(self, status, kind, *, code="", error_type="", failure_class=""):
        super().__init__(f"生图接口HTTP {status}", status)
        self.kind = kind
        self.code = code
        self.error_type = error_type
        self.failure_class = failure_class or kind


class EmptyImageError(NativeReplyError):
    """上游返回成功却没有可用图片：属于首次失败，可按校验后的描述再试一次。"""


class ImageTimeoutError(NativeReplyError):
    """按配置重试耗尽后仍然超时：明确失败，不再发起下一次请求。"""

    def __init__(self):
        super().__init__("生图整轮超时", 0)
        self.kind = "timeout"
        self.failure_class = "timeout"


def _error_identifier(value):
    """仅保留短错误标识；正文、地址及凭据形态不能进入日志。"""
    if (not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value) is None
            or value.lower().startswith(("sk-", "sk_"))):
        return ""
    return value


def upstream_detail(payload):
    """上游在成功状态码里返回的错误说明；去掉地址后截断，只用于排查，不外发。"""
    error = payload.get("error") if isinstance(payload, dict) else None
    text = error.get("message") if isinstance(error, dict) else error
    if not isinstance(text, str) or not text.strip():
        return "-"
    return re.sub(r"https?://\S+", "<url>", text.strip())[:200]


def payload_failure(status, payload):
    """HTTP 成功不代表生图成功；两种响应分支共用错误体分类。"""
    error = payload.get("error") if isinstance(payload, dict) else None
    error = error if isinstance(error, dict) else {}
    code = _error_identifier(error.get("code"))
    error_type = _error_identifier(error.get("type"))
    lowered = code.lower()
    if status == 451 or lowered in {"content_safety", "content_filter"}:
        # 451/内容安全是明确的策略拒绝。不能靠自动改写绕过审核，
        # 交给更高层走“调整画面还是算了”的终态，不再同句重试。
        kind = "content_rejected"
        failure_class = "policy_rejected"
    elif lowered == "content_policy_violation":
        # 402/400 的 content_policy_violation 仍按原有可改词重试处理；
        # 只有 451 或明确 content_safety 才升级为不可自动改写的策略拒绝。
        kind = "content_rejected"
        failure_class = "content_rejected"
    elif status == 429 or lowered in {"rate_limit_exceeded", "rate_limited", "too_many_requests"}:
        kind = "rate_limited"
        failure_class = "rate_limited"
    elif status >= 500:
        # 5xx 可能已执行，仍按 result_unknown 处理；但分类上属于可重试的
        # 上游瞬时故障，供 LE 在确认未发送时退避重试。
        kind = "result_unknown"
        failure_class = "provider_transient"
    elif (400 <= status < 500 or lowered in {
            "invalid_api_key", "authentication_error", "permission_denied", "model_not_found",
            "invalid_request_error", "invalid_parameter", "unsupported_model",
    } or error_type.lower() in {"invalid_request_error", "authentication_error", "permission_error"}):
        kind = "provider_error"
        failure_class = "provider_error"
    else:
        # 未知上游错误仍可能已执行，不能凭 HTTP 200/5xx 自动重新收费。
        kind = "result_unknown"
        failure_class = "result_unknown"
    return ImageRequestError(status, kind, code=code, error_type=error_type,
                             failure_class=failure_class)


def http_failure(status, detail):
    try:
        payload = json.loads(detail)
    except (ValueError, TypeError):
        payload = None
    return payload_failure(status, payload)


REASONS = {
    "prompt_too_long": "描述太长，我先保留画面要点再整理一下。",
    "prompt_adjustment_required": "这张的画面需要你确认调整，我先停在这里。",
    "content_rejected": "这张没能弄好，有些内容我暂时做不了。",
    "rate_limited": "这会儿还做不了，这张还没开始。",
    "provider_error": "这次没能开始，我先停一下，看看哪里出了岔子。",
    "result_unknown": "这次还没拿到图片，我先看看有没有做好。",
    "delivery_unknown": "图片已经弄好了，不过我还不确定你有没有收到，先确认一下。",
    "quota_exhausted": "今天的图片数量已经到上限了，这张得等一等。",
    "quota_busy": "这会儿暂时接不了新图，这张还没开始。",
    "reference_missing": "这张照片我这边没打开，你重新发我一下原图？",
}
# 重试耗尽后的超时只换失败类型与回执分类；给用户的说明沿用现有“这次没能开始”。
REASONS["timeout"] = REASONS["provider_error"]


def describe_failure(exc, *, requested):
    kind = getattr(exc, "kind", None)
    if kind not in REASONS:
        kind = "result_unknown" if requested else "provider_error"
    if isinstance(exc, asyncio.TimeoutError) and requested:
        kind = "result_unknown"
    return kind, REASONS[kind]


def failure_class_of(exc, kind, *, requested):
    """稳定失败分类；不把上游正文或地址带出去。"""
    explicit = str(getattr(exc, "failure_class", "") or "")
    if explicit:
        return explicit
    if isinstance(exc, asyncio.TimeoutError):
        return "provider_transient" if requested else "provider_error"
    return {
        "content_rejected": "content_rejected",
        "rate_limited": "rate_limited",
        "provider_error": "provider_error",
        "result_unknown": "result_unknown",
        "delivery_unknown": "delivery_unknown",
        "quota_exhausted": "quota_exhausted",
        "prompt_too_long": "prompt_too_long",
        "prompt_adjustment_required": "prompt_adjustment_required",
        "timeout": "timeout",
        "reference_missing": "reference_missing",
    }.get(kind, "result_unknown" if requested else "provider_error")
