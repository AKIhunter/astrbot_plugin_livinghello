"""One-version dual-write for LivingHello event extras read by LivingEmotion.

LivingEmotion reads these keys across the plugin boundary. Keep writing the
legacy ``_at_guard_*`` names for one release so a rollback to the previous
LivingHello still sees the same delivery state. Delete the legacy writes in
the next release once LivingEmotion only reads ``_livinghello_*``.
"""

import json

try:  # 4.30+ cron 唤醒事件；4.29 继续依赖 cron_job extra。
    from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
except ImportError:  # pragma: no cover - 旧宿主与离线测试替身
    AgentWakeupEvent = None

CRON_CONTEXT_TITLE = "# CRON JOB CONTEXT"

LEGACY_PREFIX = "_at_guard_"
NEW_PREFIX = "_livinghello_"
DUAL_WRITE_KEYS = frozenset({
    "_livinghello_delivery_plan",
    "_livinghello_delivery_blocked",
    "_livinghello_superseded",
    "_livinghello_send_check",
})


def set_extra(event, key, value):
    """Write the new key; mirror cross-plugin keys to the legacy name."""
    setter = getattr(event, "set_extra", None)
    if not callable(setter):
        return
    setter(key, value)
    if key in DUAL_WRITE_KEYS:
        setter(LEGACY_PREFIX + key[len(NEW_PREFIX):], value)


def get_extra(event, key, default=None):
    """Read the new key, falling back to the legacy name LivingEmotion may write.

    LivingEmotion before 0.14.1 still reports these reasons under ``_at_guard_*``;
    reading only the new name would misread an intentional discard as a
    delivery failure.
    """
    getter = getattr(event, "get_extra", None)
    if not callable(getter):
        return default
    value = getter(key)
    if value is not None:
        return value
    if key in DUAL_WRITE_KEYS:
        value = getter(LEGACY_PREFIX + key[len(NEW_PREFIX):])
        if value is not None:
            return value
    return default


def is_agent_wakeup_cron(event):
    """Return True only for a 4.30+ AgentWakeupEvent whose source is cron."""
    if getattr(event, "source", None) != "cron":
        return False
    if AgentWakeupEvent is not None and isinstance(event, AgentWakeupEvent):
        return True
    # 离线测试或旧宿主没有该类型时按精确类名识别，普通消息不会命中。
    return type(event).__name__ == "AgentWakeupEvent"


def is_cron_event(event):
    """Identify scheduled tasks on both host versions.

    4.29 CronMessageEvent uses the platform name ``cron`` and carries a
    ``cron_job`` extra. 4.30 AgentWakeupEvent keeps the target platform name
    and only exposes ``source="cron"``.
    """
    getter = getattr(event, "get_extra", None)
    if callable(getter):
        try:
            if getter("cron_job"):
                return True
        except Exception:
            pass
    if is_agent_wakeup_cron(event):
        return True
    try:
        return str(event.get_platform_name() or "") == "cron"
    except Exception:
        return False


def _cron_job_payload(event):
    """Decode the JSON object following the CRON JOB CONTEXT title, if any."""
    text = getattr(event, "message_str", "") or ""
    anchor = text.find(CRON_CONTEXT_TITLE)
    if anchor < 0:
        return None
    brace = text.find("{", anchor)
    if brace < 0:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(text[brace:])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def cron_job_marker(event):
    """Build cron_job from real 4.30 wakeup fields; never invent business data."""
    marker = {}
    source_id = getattr(event, "source_id", None)
    if isinstance(source_id, str) and source_id:
        marker["id"] = source_id
    payload = _cron_job_payload(event)
    if payload is not None:
        job_id = payload.get("id")
        if isinstance(job_id, str) and job_id:
            marker["id"] = job_id
        if isinstance(payload.get("run_once"), bool):
            marker["run_once"] = payload["run_once"]
        for key in ("name", "note"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                marker[key] = value
    return marker


def ensure_cron_marker(event):
    """Backfill cron_job for a 4.30 cron wakeup without touching 4.29 extras."""
    getter = getattr(event, "get_extra", None)
    setter = getattr(event, "set_extra", None)
    existing = None
    if callable(getter):
        try:
            existing = getter("cron_job")
        except Exception:
            existing = None
    if existing:
        return existing
    if not is_agent_wakeup_cron(event) or not callable(setter):
        return None
    marker = cron_job_marker(event)
    if marker:
        setter("cron_job", marker)
        return marker
    return None
