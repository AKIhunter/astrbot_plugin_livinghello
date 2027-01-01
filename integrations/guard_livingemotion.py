"""Read-only livingEmotion v1 cooperation; no prompt writer or sender."""
from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Mapping
try:
    from .guard_coupling import enabled as coupling_enabled
except ImportError:
    from integrations.guard_coupling import enabled as coupling_enabled

PLUGIN = "astrbot_plugin_livingemotion"
STATE_MARKER = "<!--livingemotion:state:v1-->"
API_TIMEOUT = 0.5


async def current_emotion(context, event, config=None):
    """读取公开 v1 快照；不可用/越界/重载均不猜测情绪。"""
    api, scope = await _current(context, event, "get_current_emotion", config)
    if api is None:
        return None
    try:
        value = await asyncio.wait_for(
            api.get_current_emotion(context=scope, event=event), API_TIMEOUT)
        data = value.get("data") if isinstance(value, dict) else None
        if (not _same_request(context, event, api, scope)
                or value.get("status") != "ok" or value.get("api_version") != 1
                or not isinstance(data, dict) or data.get("mode") != "active"
                or data.get("may_influence_reply") is not True):
            return None
        if config is not None and not coupling_enabled(context, config, "livingemotion"):
            return None
        emotions = data.get("emotions")
        if not isinstance(emotions, dict):
            return None
        for key in ("anger", "sadness", "fear"):
            n = emotions.get(key)
            if isinstance(n, bool) or not isinstance(n, (int, float)) \
                    or not math.isfinite(n) or not 0 <= n <= 1:
                return None
        return dict(emotions=emotions.copy(), labels=list(data.get("labels") or [])[:8])
    except Exception:
        return None


def is_state_line(text):
    return isinstance(text, str) and text.startswith(STATE_MARKER)


def _same_request(context, event, api, scope):
    latest = context.get_registered_star(PLUGIN)
    return (getattr(latest, "activated", False)
            and getattr(getattr(latest, "star_cls", None), "api", None) is api
            and event.get_extra("livingemotion:context") == scope)


async def _current(context, event, operation, config=None):
    """Never retain a plugin instance or accept a context derived from text."""
    try:
        if config is not None:
            if not coupling_enabled(context, config, "livingemotion"):
                return None, None
        meta = context.get_registered_star(PLUGIN)
        api = getattr(getattr(meta, "star_cls", None), "api", None)
        if not getattr(meta, "activated", False) or getattr(api, "api_version", None) != 1:
            return None, None
        scope = event.get_extra("livingemotion:context")
        if not isinstance(scope, Mapping):
            return None, None
        scope = dict(scope)
        group = str(event.get_group_id() or "")
        sender = str(event.get_sender_id() or "")
        route = str(getattr(event, "unified_msg_origin", "") or "")
        if (not route or not sender or scope.get("route") != route
                or scope.get("account_id") != sender
                or scope.get("scene_kind") != ("group" if group else "private")
                or scope.get("scene_id") != (group or sender)):
            return None, None
        # v1 增加可选范围参数，旧版无参数实现继续兼容。
        scoped = "context" in inspect.signature(api.get_capabilities).parameters
        caps = await asyncio.wait_for(api.get_capabilities(context=scope) if scoped
                                      else api.get_capabilities(), API_TIMEOUT)
        if (not isinstance(caps, dict) or caps.get("api_version") != 1
                or caps.get("status") != "ok" or caps.get("mode") != "active"
                or caps.get("enabled") is False
                or not caps.get("instance_id") or caps["instance_id"] != scope.get("instance_id")
                or operation not in caps.get("operations", [])):
            return None, None
        # Discovery may have awaited across a reload.
        if not _same_request(context, event, api, scope):
            return None, None
        if config is not None and not coupling_enabled(context, config, "livingemotion"):
            return None, None
        return api, scope
    except Exception:
        return None, None


async def availability_reason(context, event, *, unsolicited, config=None):
    """An unavailable provider is not permission; existing local gates still run."""
    api, scope = await _current(context, event, "get_availability", config)
    if api is None:
        return ""
    try:
        value = await asyncio.wait_for(api.get_availability(scope), API_TIMEOUT)
        if config is not None and not coupling_enabled(context, config, "livingemotion"):
            return ""
        if (not _same_request(context, event, api, scope)
                or not isinstance(value, dict) or value.get("api_version") != 1
                or value.get("status") != "ok"
                or not isinstance(value.get("available"), bool)
                or not isinstance(value.get("block_chat"), bool)):
            return ""
        # Only the trusted producer's real wake/admin handlers may set this marker.
        if event.get_extra("livingemotion:control_request") in {"wake", "admin"}:
            return ""
        if value["block_chat"]:
            return "livingemotion_block_chat"
        if unsolicited and not value["available"]:
            return "livingemotion_unavailable"
    except Exception:
        pass
    return ""


async def state_lines(context, event, req, config=None):
    api, _ = await _current(context, event, "get_bot_state", config)
    if api is None:
        return []
    # The producer owns injection; the gate consumes at most its first state block.
    for part in getattr(req, "extra_user_content_parts", []) or []:
        text = getattr(part, "text", "")
        if is_state_line(text):
            return [text[:6000]]
    return []


async def image_permission(context, event, config=None):
    """耦合关闭保留独立模式；已启用时无法核验不能当作允许生图。"""
    if (config or {}).get("coupling_livingemotion_enabled", False) is not True:
        return None
    if event.get_extra("livingemotion:context") is None and event.get_extra("cron_job"):
        try:
            meta = context.get_registered_star(PLUGIN)
            api = getattr(getattr(meta, "star_cls", None), "api", None)
            if getattr(meta, "activated", False) and callable(getattr(api, "get_action_policy", None)):
                await asyncio.wait_for(api.get_action_policy(None, event=event), API_TIMEOUT)
        except Exception:
            pass
    api, scope = await _current(context, event, "get_action_policy", config)
    denied = {"allowed": False, "reason": "relationship_unavailable"}
    if api is None:
        return denied
    try:
        value = await asyncio.wait_for(api.get_action_policy(scope, event=event), API_TIMEOUT)
        if (not _same_request(context, event, api, scope)
                or not coupling_enabled(context, config, "livingemotion")
                or not isinstance(value, dict) or value.get("status") != "ok"
                or value.get("contract") != "livingemotion.image-policy.v1"
                or not isinstance(value.get("data"), dict)
                or type(value["data"].get("allowed")) is not bool):
            return denied
        return value["data"]
    except Exception:
        return denied


async def image_followup(context, event, config=None, *, promise_id=None, prompt=None,
                         reference_asset=None, followup_action=None):
    """版本化的登记/恢复回执；不访问 LE 配置、存储或私有服务。"""
    operation = "resume_image_followup" if promise_id is not None else "handoff_image_failure"
    api, scope = await _current(context, event, operation, config)
    if api is None:
        return None
    try:
        kwargs = {"event": event}
        if promise_id is not None:
            kwargs.update(promise_id=promise_id, prompt=prompt)
            if followup_action is not None:
                kwargs["followup_action"] = followup_action
            if reference_asset:
                kwargs["reference_asset"] = reference_asset
        value = await asyncio.wait_for(getattr(api, operation)(scope, **kwargs), 5.0)
        if (not _same_request(context, event, api, scope)
                or not coupling_enabled(context, config, "livingemotion")
                or not isinstance(value, dict)):
            return None
        if promise_id is not None and value.get("status") == "rejected":
            return {"status": "rejected", "reason": value.get("reason_code")}
        if (value.get("status") != "ok"
                or value.get("contract") != "livingemotion.image-followup.v1"
                or not isinstance(value.get("data"), dict)):
            return None
        return value["data"]
    except Exception:
        # 可能已落库但回执超时；重交原请求只会拿到同一条待办。
        return None


async def image_result(context, event, config=None, *, bind=False):
    """通过版本化接口关联、结算原事项，不跨插件读取私有存储。"""
    operation = "bind_image_promise" if bind else "settle_image_promise"
    api, scope = await _current(context, event, operation, config)
    if api is None:
        return None
    try:
        value = await asyncio.wait_for(getattr(api, operation)(scope, event=event), 5.0)
        if (not _same_request(context, event, api, scope)
                or not coupling_enabled(context, config, "livingemotion")
                or not isinstance(value, dict) or value.get("status") != "ok"
                or value.get("contract") != "livingemotion.image-result.v1"
                or not isinstance(value.get("data"), dict)):
            return None
        return value["data"]
    except Exception:
        # 可能已提交：回执超时不能触发重新收费。
        return None


async def image_prompt_retry_ready(context, event, config=None):
    """发送失败说明前核验 LE 能否承接改词；旧版或独立模式保留调整询问。"""
    api, scope = await _current(context, event, "get_image_prompt_retry_policy", config)
    if api is None:
        return False
    try:
        value = await asyncio.wait_for(api.get_image_prompt_retry_policy(scope, event=event), API_TIMEOUT)
        return bool(_same_request(context, event, api, scope)
                    and isinstance(value, dict) and value.get("status") == "ok"
                    and value.get("contract") == "livingemotion.image-prompt-retry.v1"
                    and isinstance(value.get("data"), dict) and value["data"].get("allowed") is True)
    except Exception:
        return False
