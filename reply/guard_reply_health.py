"""回复闭环监测：只认最终投递证据；管理员提醒共用持久化的十分钟额度。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, closing
from datetime import datetime
import json
import math
import re
import sqlite3
import time
import uuid
from pathlib import Path

from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, Plain, Reply

try:
    from ..event_compat import get_extra as _compat_extra
    from ..event_compat import is_cron_event as _is_cron_event
    from ..integrations.guard_tool_result import failed as tool_result_failed
except ImportError:  # 兼容独立离线入口
    from event_compat import get_extra as _compat_extra
    from event_compat import is_cron_event as _is_cron_event
    from integrations.guard_tool_result import failed as tool_result_failed

KEY = "_livinghello_reply_health"
NO_REPLY_TOKEN = "[[ASTRBOT_NO_REPLY]]"
WINDOW = 600
# 同一会话 + 同一上游的连续失败在 120 秒内只算一个 incident；
# incident 本身 600 秒内最多提醒一次，避免同一故障刷屏。
INCIDENT_WINDOW = 120.0
INCIDENT_THROTTLE = 600.0
LAYER_BY_KEY = {
    "classifier": "classifier",
    "vision": "vision",
    "understand_image": "vision",
    "understand_voice": "vision",
    "main_model": "main_model",
    "main_fallback": "main_fallback",
}
# 可单独勾选通知的模型；tts 由宿主执行，只能间接感知，默认不提醒。
MODEL_WATCH = {
    "classifier": "判断模型",
    "vision": "判定看图模型",
    "understand_image": "图片理解模型",
    "understand_voice": "语音转写模型",
    "main_model": "主对话模型",
    "tts": "语音回复模型",
    "image_gen": "AI 生图模型",
    "prompt_text": "提示词调整模型",
}
# 告警里告诉管理员该去改哪一项配置，以及可以手动改或让 Bot 帮忙。
MODEL_CONFIG_HINT = {
    "prompt_text": "生图设置 → 提示词调整模型（prompt_text_provider_id）",
    "image_gen": "生图设置 → 生图模型（provider_id）",
    "main_model": "AstrBot 模型设置 → 主对话模型（provider_id / fallback_provider_ids）",
    "main_fallback": "AstrBot 模型设置 → 回退模型（fallback_provider_ids）",
    "classifier": "判定设置 → 判定用的小模型（classifier_provider_id）",
    "vision": "多模态设置 → 视觉模型（vision_shared_provider_id）",
    "understand_image": "图片理解设置 → 图片理解模型",
    "understand_voice": "语音理解设置 → 语音理解模型（understand_voice_provider_id）",
    "tts": "语音回复设置 → 默认 TTS 模型（provider_tts_settings.provider_id）",
}
LAYERS = {"classifier", "preparation", "main_model", "delivery", "pipeline"}
INTENTIONAL = {
    "message_recalled", "policy_changed", "blacklist_user", "blacklist_group",
    "whitelist_user", "whitelist_group", "graylist_user", "graylist_group",
    "no_reply", "new_message", "stale_context", "expired", "duplicate",
    "message_expired", "context_changed",
    # 以下由 LivingEmotion 在丢弃已生成回复时回传：属于主动取消，不是发送失败。
    "superseded_by_new_message", "configuration_changed", "memory_evidence_changed",
    "watermark_unverified", "send_check_error", "event_stopped", "streaming_conflict",
    "mode_inactive",
}
CATEGORIES = {"timeout", "connection_error", "http_429", "http_5xx", "empty_response",
              "protocol_error", "authentication_error", "provider_missing",
              "configuration_error", "send_unknown", "final_message_missing",
              "model_reply_missing", "completion_timeout", "preparation_failed",
              "quota_exhausted", "model_execution_error",
              "tool_call_failed", "tool_not_called"}

# 统一处置口径：与 multi_api_router 的路由策略保持一致，各层只认这四个值。
RETRY_THEN_ROTATE = "retry_then_rotate"
ROTATE_NOW_REPORT = "rotate_now_report"
NOT_AN_ERROR = "not_an_error"
FAIL_REPORT = "fail_report"

# 类别 -> 处置。429 与 5xx/超时/连接错误同属「上游暂时不可用」，
# 走同一条「原地重试一次 -> 仍失败换候选」的路径，不再按状态码单独特判。
DISPOSITION_BY_CATEGORY = {
    "http_429": RETRY_THEN_ROTATE,
    "http_5xx": RETRY_THEN_ROTATE,
    "timeout": RETRY_THEN_ROTATE,
    "connection_error": RETRY_THEN_ROTATE,
    "empty_response": RETRY_THEN_ROTATE,
    "protocol_error": RETRY_THEN_ROTATE,
    "model_execution_error": RETRY_THEN_ROTATE,
    "quota_exhausted": ROTATE_NOW_REPORT,
    "authentication_error": ROTATE_NOW_REPORT,
    "configuration_error": ROTATE_NOW_REPORT,
    "provider_missing": FAIL_REPORT,
    # 以下类别由投递/收尾阶段显式写入，不是可重试的上游故障。
    "send_unknown": FAIL_REPORT,
    "final_message_missing": FAIL_REPORT,
    "model_reply_missing": FAIL_REPORT,
    "completion_timeout": FAIL_REPORT,
    "preparation_failed": FAIL_REPORT,
    "tool_call_failed": FAIL_REPORT,
    "tool_not_called": FAIL_REPORT,
}

_QUOTA_WORDS = ("not enough quota", "insufficient_quota", "insufficient balance",
                "quota exceeded", "余额不足", "额度不足")
_PROTOCOL_WORDS = ("protocol", "invalid response format")
# 从被包装过的文案里取状态码；前后不能再接数字，避免把毫秒/端口当状态码。
_STATUS_IN_TEXT = re.compile(r"(?<!\d)([1-5]\d{2})(?!\d)")


def _status_of(value):
    """从 int、异常链的 status_code 或文案里取 HTTP 状态码。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 100 <= value <= 599 else None
    if isinstance(value, BaseException):
        seen, current = set(), value
        for _ in range(5):
            if current is None or id(current) in seen:
                break
            seen.add(id(current))
            status = getattr(current, "status_code", None)
            if status is None:
                response = getattr(current, "response", None)
                status = getattr(response, "status_code", None)
                if status is None:
                    status = getattr(response, "status", None)
            try:
                status = int(status)
            except (TypeError, ValueError):
                status = None
            if status is not None and 100 <= status <= 599:
                return status
            current = current.__cause__ or current.__context__
        text = str(value)
    else:
        text = str(value or "")
    match = _STATUS_IN_TEXT.search(text)
    return int(match.group(1)) if match else None


def _type_names(value):
    if not isinstance(value, BaseException):
        return set()
    names, seen, current = set(), set(), value
    for _ in range(5):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        names.add(type(current).__name__.casefold())
        current = current.__cause__ or current.__context__
    return names


def classify(value):
    """全链路唯一的错误分类入口：返回 (category, disposition)。

    disposition 只有四种：retry_then_rotate / rotate_now_report /
    not_an_error / fail_report。router 与 LivingHello 各层必须共用这一口径，
    禁止再按单个状态码写分支。
    """
    text = str(value or "").strip()
    folded = text.casefold()
    # 已经归一化的类别（含判定层原因码）直接查表，避免二次误判。
    if folded == NOT_AN_ERROR:
        return NOT_AN_ERROR, NOT_AN_ERROR
    if folded in DISPOSITION_BY_CATEGORY:
        return folded, DISPOSITION_BY_CATEGORY[folded]
    if folded in INTENTIONAL:
        return NOT_AN_ERROR, NOT_AN_ERROR
    # 配额类必须先于状态码判断：403/429 既可能是限流，也可能是欠费。
    if any(word in folded for word in _QUOTA_WORDS):
        return "quota_exhausted", ROTATE_NOW_REPORT
    if any(word in folded for word in _PROTOCOL_WORDS):
        return "protocol_error", RETRY_THEN_ROTATE
    status = _status_of(value)
    if status is not None:
        if status == 402:
            return "quota_exhausted", ROTATE_NOW_REPORT
        if status in {401, 403}:
            return "authentication_error", ROTATE_NOW_REPORT
        if status in {400, 404, 422}:
            return "configuration_error", ROTATE_NOW_REPORT
        if status == 408:
            return "timeout", RETRY_THEN_ROTATE
        if status == 429:
            return "http_429", RETRY_THEN_ROTATE
        if 500 <= status <= 599:
            return "http_5xx", RETRY_THEN_ROTATE
    if isinstance(value, TimeoutError):
        return "timeout", RETRY_THEN_ROTATE
    if isinstance(value, ConnectionError):
        return "connection_error", RETRY_THEN_ROTATE
    names = _type_names(value)
    if any("timeout" in name or "timedout" in name for name in names):
        return "timeout", RETRY_THEN_ROTATE
    if any(any(token in name for token in (
            "connection", "connecterror", "networkerror", "dnserror",
            "sslerror", "tlserror")) for name in names):
        return "connection_error", RETRY_THEN_ROTATE
    if any("ratelimit" in name or "toomanyrequests" in name for name in names):
        return "http_429", RETRY_THEN_ROTATE
    if any(any(token in name for token in (
            "serviceunavailable", "internalserver", "badgateway")) for name in names):
        return "http_5xx", RETRY_THEN_ROTATE
    if any(any(token in name for token in (
            "authentication", "unauthorized", "permissiondenied", "forbidden"))
           for name in names):
        return "authentication_error", ROTATE_NOW_REPORT
    if any(any(token in name for token in (
            "configuration", "configerror", "badrequest", "invalidrequest",
            "providernotfound")) for name in names):
        return "configuration_error", ROTATE_NOW_REPORT
    # 上游插件常把异常抹成裸 RuntimeError，只剩中文文案可读。
    if "超过总时限" in text or "route timeout" in folded or "route_timeout" in folded:
        return "timeout", RETRY_THEN_ROTATE
    if "没有可调用的上游" in text or "无可用上游" in text or "no upstream" in folded:
        return "provider_missing", FAIL_REPORT
    if "no provider" in folded or "provider not found" in folded:
        return "provider_missing", FAIL_REPORT
    if "rate limit" in folded or "too many requests" in folded:
        return "http_429", RETRY_THEN_ROTATE
    if "timeout" in folded or "timed out" in folded:
        return "timeout", RETRY_THEN_ROTATE
    if "connection" in folded:
        return "connection_error", RETRY_THEN_ROTATE
    if re.search(r"\b50[0-9]\b", folded):
        return "http_5xx", RETRY_THEN_ROTATE
    if re.search(r"\b(?:401|403)\b", folded):
        return "authentication_error", ROTATE_NOW_REPORT
    return "model_execution_error", RETRY_THEN_ROTATE


ERROR_LABELS = {
    "quota_exhausted": "上游账户余额或额度不足",
    "timeout": "模型请求超时", "connection_error": "上游连接失败",
    "http_429": "上游限流", "http_5xx": "上游服务异常",
    "authentication_error": "上游认证或权限异常",
    "empty_response": "模型返回为空", "model_execution_error": "模型执行异常",
    "model_reply_missing": "未取得最终模型回复",
    "final_message_missing": "最终回复未确认发送",
    "send_unknown": "回复发送失败或结果未确认",
    "completion_timeout": "回复流程超时", "preparation_failed": "消息准备失败",
    "tool_call_failed": "发送工具调用失败", "tool_not_called": "未调用发送工具",
}


def safe_excerpt(value, limit=160):
    """提醒只带当前消息摘录，凭据、地址、文件路径和大编码先脱敏。"""
    text = str(value or "")
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*", "[私钥已隐藏]", text)
    # JSON/单引号键的闭引号也属于键；先吞完整的带引号值，避免空格/转义值漏出。
    text = re.sub(
        r"""(?ix)(?<![\w])["']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|
        token|password|密码|secret|authorization|bili_jct|sessdata)["']?
        \s*[=:：]\s*(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|[^\s,，;；}\]]+)""",
        "[凭据已隐藏]", text)
    text = re.sub(r"(?i)\b(?:bearer\s+\S+|(?:sk-|sessdata=)[^\s,，;；]+)", "[凭据已隐藏]", text)
    text = re.sub(r"(?:https?://|data:)[^\s]+", "[地址已隐藏]", text)
    text = re.sub(r"(?:/(?:Users|home|root|opt|var|tmp|etc)/|[A-Za-z]:\\)[^\s]+",
                  "[路径已隐藏]", text)
    text = re.sub(r"[A-Za-z0-9+/=_-]{64,}", "[长编码已隐藏]", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def session_label(event):
    """告警会话标识：群聊只取群号，私聊只取对方 QQ；缺失时返回 -。"""
    if event is None:
        return "-"
    def read(name):
        getter = getattr(event, name, None)
        if not callable(getter):
            return ""
        try:
            return str(getter() or "").strip()
        except Exception:
            return ""
    group = read("get_group_id")
    if group:
        return "群 " + safe_excerpt(group, 32)
    sender = read("get_sender_id")
    if sender:
        return "私聊 " + safe_excerpt(sender, 32)
    return "-"


def session_key(event):
    """告警聚合键：同一会话内的同一上游才合并，不跨群/私聊。"""
    if event is None:
        return "-"
    def read(name):
        getter = getattr(event, name, None)
        if not callable(getter):
            return ""
        try:
            return str(getter() or "").strip()
        except Exception:
            return ""
    group = read("get_group_id")
    if group:
        return "group:" + group
    sender = read("get_sender_id")
    if sender:
        return "private:" + sender
    return str(getattr(event, "unified_msg_origin", "") or "") or "-"


def normalize_identity(provider_id="", model=""):
    """统一告警身份：实际 provider + 实际模型。

    路由会把 ``provider::model`` 或 ``router:upstream_N::model`` 编进字段，
    这里只拆一次，输出 ``multi_api_router:upstream_1 | grok-4.7`` 这种口径。
    """
    pid = str(provider_id or "").strip()
    mdl = str(model or "").strip()
    if "::" in mdl:
        left, right = mdl.split("::", 1)
        if left.strip():
            pid = left.strip()
        if right.strip():
            mdl = right.strip()
    if "::" in pid:
        left, right = pid.split("::", 1)
        pid = left.strip()
        if not mdl and right.strip():
            mdl = right.strip()
    return pid or "-", mdl or "-"


def router_identity(plugin, provider_id, model):
    """路由父 provider + 唯一同名模型时，补成实际上游 provider。"""
    pid, mdl = normalize_identity(provider_id, model)
    if not pid or not mdl or pid == "-":
        return pid, mdl
    try:
        try:
            from ..integrations.guard_router_connections import router_connections
        except ImportError:
            from integrations.guard_router_connections import router_connections
        connections = router_connections(getattr(plugin, "context", None))
    except Exception:
        return pid, mdl
    if not isinstance(connections, dict) or not connections:
        return pid, mdl
    if pid in connections:
        return pid, mdl
    matches = [key for key, row in connections.items()
               if isinstance(row, dict) and str(row.get("model") or "") == mdl]
    if len(matches) == 1:
        return matches[0], mdl
    return pid, mdl


def error_category(value):
    """兼容旧调用：只返回类别；处置统一由 classify() 给出。"""
    return classify(value)[0]


def qq_ids(raw):
    if isinstance(raw, str):
        raw = re.split(r"[\s,，;；]+", raw.strip())
    if not isinstance(raw, (list, tuple, set)):
        return []
    return list(dict.fromkeys(str(v).strip() for v in raw
                             if not isinstance(v, bool)
                             and re.fullmatch(r"[1-9][0-9]{0,19}", str(v).strip())))[:20]


def send_accepted(value):
    """AstrBot 的 None 是标准成功返回；显式负回执不算成功。"""
    if value is False:
        return False
    if isinstance(value, dict):
        if value.get("status") in {"failed", "error"} or value.get("success") is False:
            return False
        if value.get("retcode") not in (None, 0, "0"):
            return False
    return True


def substantive(chain):
    return any(not isinstance(c, (At, Reply))
               and (not isinstance(c, Plain) or c.text.strip()) for c in chain or [])


def is_cron_event(event):
    """4.29 平台名 cron；4.30 认 AgentWakeupEvent(source=cron)，也认已补的 extra。"""
    return _is_cron_event(event)


def tool_result_text(tool_result):
    """工具结果只取文本；CallToolResult.content 是带 text 的分片列表。"""
    if tool_result is None:
        return ""
    content = getattr(tool_result, "content", None)
    if content is not None:
        return "\n".join(str(getattr(part, "text", "") or "") for part in content)
    if isinstance(tool_result, bytes):
        return tool_result.decode("utf-8", "replace")
    return str(tool_result)


def tool_result_delivered(tool_name, tool_result):
    """只认 send_message_to_user 的成功回执；异常返回和 error: 前缀都不算送达。"""
    if str(tool_name or "") != "send_message_to_user" or tool_result is None:
        return False, ""
    text = tool_result_text(tool_result)
    if tool_result_failed(tool_result):
        return False, text
    if text.strip().lower().startswith("error:"):
        return False, text
    return True, text


class ReminderStore:
    """先原子认领再发送。崩溃/超时不释放额度，不重试未知写入。"""
    def __init__(self, directory):
        self.path = Path(directory) / "reply_health.sqlite3" if directory else None
        self.health = "ready" if self.path else "unavailable"

    @contextmanager
    def _db(self):
        if self.path is None:
            raise OSError("storage unavailable")
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            self.path.chmod(0o600)
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS health (id INTEGER PRIMARY KEY, payload TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS reminder (id INTEGER PRIMARY KEY, claimed REAL)")
                db.execute("CREATE TABLE IF NOT EXISTS reminder_kinds "
                           "(kind TEXT PRIMARY KEY, claimed REAL)")
                yield db

    def read(self):
        try:
            with self._db() as db:
                row = db.execute("SELECT payload FROM health WHERE id=1").fetchone()
                claim = db.execute("SELECT claimed FROM reminder WHERE id=1").fetchone()
            self.health = "ready"
            return (json.loads(row[0]) if row else {}), (claim[0] if claim else None)
        except (OSError, sqlite3.Error, ValueError):
            self.health = "unavailable"
            return {}, None

    def save(self, summary):
        try:
            with self._db() as db:
                db.execute("INSERT OR REPLACE INTO health VALUES (1,?)",
                           (json.dumps(summary, ensure_ascii=False),))
            self.health = "ready"
        except (OSError, sqlite3.Error):
            self.health = "unavailable"

    def claim(self, now, window=WINDOW):
        if not math.isfinite(now):
            return False
        try:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT claimed FROM reminder WHERE id=1").fetchone()
                # 时间倒退继续抑制，不能因重载或时钟倒退重新获得额度。
                if row and now - row[0] < window:
                    return False
                db.execute("INSERT OR REPLACE INTO reminder VALUES (1,?)", (now,))
            self.health = "ready"
            return True
        except (OSError, sqlite3.Error):
            self.health = "unavailable"
            return False

    def claim_kind(self, now, window, kind="outage"):
        """按告警类型分键节流；outage 沿用旧单行，保持兼容。"""
        kind = str(kind or "outage")
        if kind == "outage":
            return self.claim(now, window)
        if not math.isfinite(now):
            return False
        try:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT claimed FROM reminder_kinds WHERE kind=?",
                                 (kind,)).fetchone()
                if row and now - row[0] < window:
                    return False
                db.execute("INSERT OR REPLACE INTO reminder_kinds VALUES (?,?)",
                           (kind, now))
            self.health = "ready"
            return True
        except (OSError, sqlite3.Error):
            self.health = "unavailable"
            return False

    def reset_prefix(self, prefix):
        """模型恢复后清掉该模型的全部错误类别节流记录。"""
        prefix = str(prefix or "")
        if not prefix:
            return False
        try:
            with self._db() as db:
                db.execute("DELETE FROM reminder_kinds WHERE substr(kind,1,?)=?",
                           (len(prefix), prefix))
            self.health = "ready"
            return True
        except (OSError, sqlite3.Error):
            self.health = "unavailable"
            return False


def report_model_fault(plugin, key, category, detail="", event=None, *,
                       provider_id="", model="", error=None,
                       error_type="", error_code="", error_message="",
                       layer="", stage="", force=False, include_sender=False,
                       title="【LivingHello】模型调用失败"):
    """后台触发一次模型级提醒；未启用或未配置监测时静默跳过。"""
    factory = getattr(plugin, "_reply_health", None)
    if not callable(factory):
        return
    if error is not None and not (error_type and error_message):
        error_type, error_code, error_message = model_error_fields(error, category)
    try:
        task = asyncio.ensure_future(factory().model_fault(
            key, category, detail=detail, event=event,
            provider_id=provider_id, model=model,
            error_type=error_type, error_code=error_code,
            error_message=error_message, layer=layer or stage,
            force=force, include_sender=include_sender, title=title))
    except Exception:
        return
    bucket = getattr(plugin, "_model_fault_tasks", None)
    if bucket is None:
        bucket = set()
        try:
            plugin._model_fault_tasks = bucket
        except Exception:
            return
    bucket.add(task)
    task.add_done_callback(bucket.discard)


def model_error_fields(value, category=""):
    """提取异常类型/错误码/错误消息；消息交给 safe_excerpt 统一脱敏。"""
    if isinstance(value, BaseException):
        error_type = type(value).__name__
        code = (getattr(value, "status_code", None)
                or getattr(value, "status", None)
                or getattr(value, "code", None) or "")
        message = str(value)
    else:
        error_type = type(value).__name__ if value is not None else (category or "ModelError")
        code = ""
        message = str(value or "")
    return (safe_excerpt(error_type, 60), safe_excerpt(str(code), 40),
            safe_excerpt(message, 200))


class ReplyHealth:
    MAX_ACTIVE = 256

    def __init__(self, plugin, clock=time.time):
        self.plugin, self.clock = plugin, clock
        self.store = ReminderStore(getattr(plugin, "data_dir", None))
        self.summary, self.claimed_at = self.store.read()
        self.active, self.tasks = {}, set()
        self.incidents = {}
        self.closed = False
        self.notification = "not_attempted"
        self.state_lock = asyncio.Lock()
        # 首次升级时继承旧通知的最近时间，不能升级后立刻重复 @。
        legacy = getattr(plugin, "classifier_outage", None)
        try:
            latest = legacy.current_event or legacy.store.load_latest()
            stamps = [float(n.sent_at) for n in latest.notifications] if latest else []
            if self.claimed_at is None and stamps and self.store.claim(max(stamps)):
                self.claimed_at = max(stamps)
        except (AttributeError, TypeError, ValueError):
            pass

    @property
    def enabled(self):
        return self.plugin.config.get("classifier_outage_recovery_enabled", False) is True

    def admins(self):
        explicit = self.plugin.config.get("outage_notify_admin_qq", [])
        if explicit:
            return qq_ids(explicit)
        try:
            return qq_ids(self.plugin.context.get_config().get("admins_id", []))
        except Exception:
            return []

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    @staticmethod
    async def storage_call(function, *args):
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # SQLite线程不可取消；重载/测试清理前必须等它完成，避免后台迟写。
            await asyncio.shield(task)
            raise

    def watch(self, event, *, expected=False):
        if self.closed:
            return None
        row = event.get_extra(KEY)
        if row is not None:
            row["expected"] |= expected
            return row
        if len(self.active) >= self.MAX_ACTIVE:
            self.plugin.logger.warning("[LivingHello] 回复监测容量已满。")
            return None
        # cron 主动任务没有 pipeline 最终投递，只能把工具发送当作送达证据。
        row = {"event": event, "service": self, "expected": expected, "model_done": False,
               "sent": 0, "failed": False, "fault": None, "ended": False,
               "cron": is_cron_event(event), "tool_sent": 0, "tool_error": False,
               "token": object(), "owner": None, "started": self.clock()}
        event.set_extra(KEY, row)
        self.active[id(event)] = row
        owner = asyncio.current_task()
        coro = owner.get_coro() if owner else None
        # 只能绑定真实 pipeline 任务；不能误绑插件回调或整个 EventBus。
        if getattr(coro, "__qualname__", "").endswith("PipelineScheduler.execute"):
            row["owner"] = owner
            owner.add_done_callback(lambda task: self._pipeline_done(row, task))
        row["watchdog"] = self.spawn(self._watchdog(row))
        return row

    def provider(self, event, provider):
        """只记录实际本轮使用的模型名称，禁止读取上游密钥与地址。"""
        row = self.watch(event, expected=True)
        if not row or provider is None:
            return
        try:
            meta = provider.meta()
            row["provider_id"] = safe_excerpt(getattr(meta, "id", ""))
            row["model"] = safe_excerpt(provider.get_model())
            row["provider_evidence"] = "agent_begin"
        except Exception:
            pass

    async def suppress_native_error(self, event, message, *, native_exception=None):
        """同时覆盖宿主直发和结果发送；只认异常类型/宿主异常上下文。"""
        row = event.get_extra(KEY)
        if not row or not event.get_group_id():
            return False
        kind = getattr(getattr(message, "result_content_type", None), "name", "")
        text = "\n".join(str(c.text) for c in getattr(message, "chain", []) or []
                         if isinstance(c, Plain))
        typed = kind == "AGENT_RUNNER_ERROR"
        native_text = (row["expected"] and not row["model_done"] and text.startswith(
            ("Error occurred while processing agent request:",
             "Error occurred during AI execution.\nError Type:")))
        if not (typed or native_text or native_exception is not None):
            return False
        # 类型/宿主except已证明Agent失败；初始化异常可能早于on_agent_begin。
        row["expected"] = True
        # 不把宿主异常原文转发给任何聊天；类别足够定位，原文留在宿主日志。
        category = error_category(
            native_exception if native_exception is not None else text)
        row["fault"] = ("main_model", category)
        error_type, error_code, error_message = model_error_fields(
            native_exception if native_exception is not None else text, category)
        if native_exception is None:
            error_type = "NativeError"
        row["fault_error_type"] = error_type
        row["fault_error_code"] = error_code
        row["fault_error_message"] = error_message
        row["failed"] = True
        if hasattr(message, "chain"):
            message.chain = []
        if hasattr(message, "async_stream"):
            message.async_stream = None
        await self.model_fault("main_model", category, event=event)
        await self.finish(event, pipeline_error=True)
        return True

    def record_failure(self, event, layer, category, at):
        if event is None:
            return {}
        trace = event.get_extra("_livinghello_trace")
        identity = trace.identity(event) if trace else {
            "request_id": event.get_extra("_livinghello_request_id") or uuid.uuid4().hex,
            "message_id": str(getattr(getattr(event, "message_obj", None), "message_id", "")),
        }
        event.set_extra("_livinghello_request_id", identity["request_id"])
        row = event.get_extra(KEY) or {}
        fault = {"layer": layer, "category": category, "at": at,
                 **{key: row[key] for key in ("provider_id", "model", "provider_evidence")
                    if row.get(key)}}
        # cron 发送工具失败：把 tool_failed 已脱敏的原文写进 reply_error.detail。
        if category == "tool_call_failed" and row.get("tool_error_reason"):
            fault["detail"] = row["tool_error_reason"]
        # 只记录当前消息；不复制历史图片、引用正文或其他会话的上下文。
        group = str(event.get_group_id() or "")
        fallback = {"ts": int(at), "gid": group,
                    "session_id": str(getattr(event, "unified_msg_origin", "")),
                    "session_type": "group" if group else "private",
                    "category": "group" if group and getattr(event, "is_at_or_wake_command", False)
                    else "public" if group else "private",
                    "mode": self.plugin.config.get("gate_mode", "enforce"),
                    "chat_data": {"current_message": {
                        "text": safe_excerpt(getattr(event, "message_str", ""), 300),
                        "message_id": identity["message_id"], "group_id": group}},
                    "gen_skipped": False}
        log = getattr(getattr(self.plugin, "engine", None), "log", None)
        if log:
            log.reply_failure(identity, fault, fallback)
        return {**identity, **fault}

    def _pipeline_done(self, row, task):
        if self.closed or row["ended"]:
            return
        error = task.cancelled()
        if not error:
            error = task.exception() is not None
        # 新消息顶替会主动 cancel 本任务：属预期取消，不能算 pipeline 故障，
        # 否则会把「已按水位静默」的轮次又拖回失败告警。
        if error and row["event"].get_extra("_livinghello_superseded"):
            error = False
        self.spawn(self.finish(row["event"], pipeline_error=error))

    async def _watchdog(self, row):
        raw = self.plugin.config.get("reply_health_timeout_seconds", 900)
        try:
            seconds = max(60, min(7200, float(raw)))
            if not math.isfinite(seconds):
                seconds = 900
        except (TypeError, ValueError):
            seconds = 900
        await asyncio.sleep(seconds)
        if not row["ended"] and not self.closed:
            await self.finish(row["event"], timed_out=True)

    def model_done(self, event, response):
        row = self.watch(event, expected=True)
        if not row:
            return
        if response is None:
            row["model_done"] = False
            return
        if getattr(response, "role", "") == "err":
            row["model_done"] = False
            text = getattr(response, "completion_text", "")
            category = error_category(text)
            row["fault"] = ("main_model", category)
            error_type, error_code, error_message = model_error_fields(text, category)
            row["fault_error_type"] = error_type
            row["fault_error_code"] = error_code
            row["fault_error_message"] = error_message
            report_model_fault(self.plugin, "main_model", category, event=event,
                               error_type=error_type, error_code=error_code,
                               error_message=error_message, layer="main_model")
            return
        # 正文为空（含只回 reasoning 被裁空）属于模型层空响应，
        # 不能留到投递层被误报成 final_message_missing。
        if hasattr(response, "completion_text"):
            body = getattr(response, "completion_text", "")
            try:
                empty = not str(body or "").strip()
            except Exception:
                empty = False
            if empty:
                row["model_done"] = False
                row["fault"] = ("main_model", "empty_response")
                row["fault_error_type"] = "EmptyResponse"
                row["fault_error_code"] = ""
                row["fault_error_message"] = "model returned empty completion_text"
                report_model_fault(
                    self.plugin, "main_model", "empty_response", event=event,
                    error_type="EmptyResponse", error_message="model returned empty response",
                    layer="main_model")
                return
        row["model_done"] = True

    def tool_failed(self, event, reason=""):
        """cron 发送工具报错：与「压根没调工具」区分，终态仍是 failed。"""
        row = event.get_extra(KEY)
        if not row or row["ended"]:
            return False
        row["tool_error"] = True
        row["tool_error_reason"] = safe_excerpt(reason, 120)
        return True

    def classifier_failed(self, event, category):
        row = self.watch(event)
        if row:
            row["fault"] = ("classifier", category)

    def arm(self, event, result, *, streaming=False):
        row = event.get_extra(KEY)
        if not row or not row["expected"] or not row["model_done"]:
            return
        if not streaming and not getattr(result, "is_llm_result", lambda: False)():
            return
        if getattr(result, "_livinghello_health_armed", False):
            return
        derive = getattr(result, "derive", None)
        try:
            result._livinghello_reply_token = row["token"]
            result._livinghello_health_armed = True
            if callable(derive):
                def tagged(chain=None):
                    packet = derive(chain)
                    packet._livinghello_reply_token = row["token"]
                    return packet
                result.derive = tagged
        except (AttributeError, TypeError):
            pass  # 不支持身份标记的宿主只能给出未确认，不能猜测成功。

    def sent(self, event, message, accepted):
        row = event.get_extra(KEY)
        if not row or getattr(message, "_livinghello_reply_token", None) is not row["token"]:
            return
        if accepted:
            row["sent"] += int(substantive(getattr(message, "chain", [])))
        else:
            row["failed"] = True

    def tool_delivered(self, event, *, target="", elapsed=0.0):
        """记录一次 send_message_to_user 成功发送；只对 cron 场景参与成功判定。"""
        row = event.get_extra(KEY)
        if not row or row["ended"]:
            return False
        row["tool_sent"] += 1
        row["tool_sent_at"] = self.clock()
        row["tool_target"] = safe_excerpt(target, 80)
        row["tool_elapsed_ms"] = round(max(0.0, float(elapsed)) * 1000, 2)
        return True

    async def finish_cron(self, event):
        """cron 任务在 Agent 结束时立即收尾，不再干等最终回复包。"""
        row = event.get_extra(KEY)
        if not row or row["ended"] or not row.get("cron"):
            return False
        await self.finish(event)
        return True

    async def finish(self, event, *, pipeline_error=False, timed_out=False):
        row = event.get_extra(KEY)
        if not row or row["ended"] or self.closed:
            return
        row["ended"] = True
        self.active.pop(id(event), None)
        watchdog = row.get("watchdog")
        if watchdog and watchdog is not asyncio.current_task():
            watchdog.cancel()
        blocked = str(_compat_extra(event, "_livinghello_delivery_blocked") or "")
        policy = event.get_extra("_livinghello_message_policy") or {}
        intentional = (blocked in INTENTIONAL or event.get_extra("_livinghello_intentional_silence")
                       or (policy and not policy.get("reply_allowed", True)))
        plan = event.get_extra("_livinghello_delivery_plan") or {}
        # 普通消息仍要求带 token 的最终回复包；cron 主动任务才允许工具送达兜底。
        cron_tool = bool(row.get("cron") and row.get("tool_sent", 0) > 0)
        delivered = (row["model_done"] and row["sent"] > 0) or cron_tool
        success = (delivered and not row["failed"]
                   and not plan.get("failed") and not pipeline_error and not timed_out)
        trace = event.get_extra("_livinghello_trace")
        if intentional or (not row["expected"] and not row["fault"]
                           and not pipeline_error and not timed_out):
            if trace and intentional:
                trace.finish(event, "silent" if policy and not policy.get("reply_allowed", True)
                             else "cancelled", blocked or policy.get("reason", "intentional_silence"))
            return
        if success:
            if trace:
                # cron 没有最终回复包，用「工具已送达」区别于普通消息的最终投递。
                trace.finish(event, "completed", "tool_delivery_confirmed"
                             if cron_tool and row["sent"] == 0 else "final_delivery_confirmed")
            async with self.state_lock:
                if not self.summary.get("failed_at") or row["started"] >= self.summary["failed_at"]:
                    self.summary["recovered_at"] = self.clock()
                    self.summary["state"] = "healthy"
                    await self.storage_call(self.store.save, dict(self.summary))
            failed_at = self.summary.get("failed_at")
            if (self.summary.get("state") == "failed" and failed_at
                    and row["started"] < failed_at):
                # 本轮内先失败后成功：告警已发，summary 不会被同一请求的成功覆盖。
                category = str(self.summary.get("category") or "")
                disposition = DISPOSITION_BY_CATEGORY.get(category, "")
                rid = str(event.get_extra("_livinghello_request_id") or "")
                self.plugin.logger.warning(
                    "[ReplyFault] code=ALARM_STALE_SUMMARY stage=hello%s%s%s "
                    "reason=本轮已投递成功但 summary 仍为 failed（本轮内先失败后成功，"
                    "成功分支不覆盖；告警已按失败发出）",
                    f" category={category}" if category else "",
                    f" disposition={disposition}" if disposition else "",
                    f" request_id={rid}" if rid else "",
                )
            return
        self.plugin.logger.warning(
            "[LH-probe] health finish: model_done=%r sent=%r failed=%r fault=%r "
            "plan_failed=%r blocked=%r expected=%r",
            row["model_done"], row["sent"], row["failed"], row["fault"],
            bool(plan.get("failed")), blocked, row["expected"],
        )
        layer, category = row["fault"] or (
            ("delivery", "tool_call_failed") if row.get("cron") and row.get("tool_error")
            else ("delivery", "tool_not_called") if row.get("cron") and not row.get("tool_sent")
            else ("delivery", "send_unknown" if row["failed"] else "final_message_missing")
            if row["model_done"] else ("main_model", "model_reply_missing"))
        if timed_out:
            layer, category = "pipeline", "completion_timeout"
        if trace:
            trace.end(event, event.get_extra("_livinghello_model_span"),
                      "timeout" if timed_out else "failed", reason=category)
            trace.record(event, "delivery", "unknown" if row["failed"] else "failed", reason=category)
            trace.finish(event, "incomplete" if timed_out else "failed", category)
        await self.failure(layer, category, event=event)

    async def failure(self, layer, category, *, event=None, platform_id="", at=None,
                      provider_id="", model="", error_type="",
                      error_code="", error_message=""):
        if self.closed:
            return 0
        now = self.clock() if at is None else float(at)
        layer = layer if layer in LAYERS else "pipeline"
        if category not in CATEGORIES:
            if category == NOT_AN_ERROR:
                # 预期静默关键字没被 finish 拦截：下一行会改判为失败并触发告警。
                rid = (str(event.get_extra("_livinghello_request_id") or "")
                       if event is not None else "")
                self.plugin.logger.warning(
                    "[ReplyFault] code=INTENTIONAL_COERCED_FAILED stage=hello "
                    "category=not_an_error disposition=not_an_error%s "
                    "reason=预期静默类别未被 finish 拦截，改判 model_reply_missing 并计失败",
                    f" request_id={rid}" if rid else "",
                )
            category = "model_reply_missing"
        # 留痕独立于提醒开关和提醒节流，避免“群里没回复、列表仍显示放行”。
        self.record_failure(event, layer, category, now)
        async with self.state_lock:
            self.summary.update(state="failed", failed_at=now, recovered_at=None,
                                layer=layer if layer in LAYERS else "pipeline",
                                category=category if category in CATEGORIES else "model_reply_missing")
            await self.storage_call(self.store.save, dict(self.summary))
        watched = {"classifier": "classifier", "main_model": "main_model",
                   "preparation": "vision"}.get(layer)
        if watched:
            return await self.model_fault(
                watched, category, event=event, platform_id=platform_id, at=now,
                provider_id=provider_id, model=model, layer=layer,
                error_type=error_type, error_code=error_code,
                error_message=error_message)
        return await self.notify(event=event, platform_id=platform_id, at=now)

    def window_seconds(self, kind="outage"):
        """两次提醒的最小间隔，按分钟配置，钳在 1 分钟到 24 小时。"""
        key = ("content_validation_alert_interval_minutes"
               if str(kind or "outage") != "outage"
               else "outage_notify_interval_minutes")
        raw = self.plugin.config.get(key, 10)
        try:
            minutes = float(raw)
        except (TypeError, ValueError):
            minutes = 10.0
        if not math.isfinite(minutes):
            minutes = 10.0
        return max(1.0, min(1440.0, minutes)) * 60.0

    def watch_model(self, key):
        if key not in MODEL_WATCH or not self.enabled:
            return False
        default = False if key == "tts" else True
        return self.plugin.config.get("outage_watch_" + key, default) is True

    def _incident(self, key, now, session, provider_id, model, session_id=""):
        incident = self.incidents.get(key)
        if (not isinstance(incident, dict)
                or now - float(incident.get("last_seen", 0) or 0) > INCIDENT_WINDOW):
            incident = {
                "id": uuid.uuid4().hex[:12],
                "session": session,
                "session_key": session_id,
                "provider_id": provider_id,
                "model": model,
                "started_at": now,
                "last_seen": now,
                "count": 0,
                "request_ids": [],
                "layers": {},
                "categories": {},
            }
            self.incidents[key] = incident
        return incident

    async def model_fault(self, key, category, *, detail="", event=None,
                          platform_id="", provider_id="", model="",
                          error_type="", error_code="", error_message="",
                          request_id="", at=None, layer="", stage="",
                          force=False, include_sender=False,
                          title="【LivingHello】模型调用失败"):
        """模型调用失败即私聊管理员；同一会话+上游 120 秒聚合一个 incident。

        force=True 用于闸门异常等必须通知的场景：只跳过“监听开关”，
        仍复用管理员列表、平台校验与持久化限频，不会绕过去重。
        include_sender=True 只给闸门异常等需要定位发送者的告警使用；
        普通模型故障仍按既有隐私口径不带发送者。
        """
        # main_fallback 没有独立开关，沿用主对话模型的提醒开关。
        if not (force or self.watch_model("main_model" if key == "main_fallback" else key)):
            return 0
        row = event.get_extra(KEY) if event is not None else None
        row = row if isinstance(row, dict) else {}
        provider_id, model = normalize_identity(
            provider_id or row.get("provider_id") or "",
            model or row.get("model") or "")
        provider_id, model = router_identity(self.plugin, provider_id, model)
        provider_id, model = provider_id[:120], model[:160]
        layer = str(layer or stage or LAYER_BY_KEY.get(key, key) or "pipeline")[:40]
        # 对外的失败层统一成 main_model / classifier / vision / main_fallback。
        layer = {"text": "classifier", "preparation": "vision"}.get(layer, layer)
        hint_key = str(stage or key or layer)
        error_type = safe_excerpt(
            error_type or row.get("fault_error_type") or category or "", 60)
        error_code = safe_excerpt(
            error_code or row.get("fault_error_code") or "", 40)
        error_message = safe_excerpt(
            error_message or row.get("fault_error_message") or detail or "", 200)
        request_id = str(request_id or (event.get_extra("_livinghello_request_id")
                                         if event is not None else "") or "")[:64]
        clean_category = (str(category) if str(category) in CATEGORIES
                          else error_category(category or error_message or error_type))
        now = self.clock() if at is None else float(at)
        sess_key = session_key(event)
        session = session_label(event)
        # 断线续报没有事件：归到该上游最近的 incident 会话，避免另开限频 key。
        if event is None:
            latest = max((item for item in self.incidents.values()
                          if isinstance(item, dict) and item.get("provider_id") == provider_id),
                         key=lambda item: float(item.get("last_seen", 0) or 0),
                         default=None)
            if latest:
                sess_key = str(latest.get("session_key") or sess_key)
                session = str(latest.get("session") or session)
        incident_key = "%s|%s" % (provider_id, sess_key)
        incident = self._incident(
            incident_key, now, session, provider_id, model, session_id=sess_key)
        incident["last_seen"] = now
        incident["model"] = model
        incident["count"] = int(incident.get("count", 0)) + 1
        if request_id and request_id not in incident["request_ids"]:
            incident["request_ids"] = (list(incident["request_ids"]) + [request_id])[-20:]
        incident["layers"][layer] = int(incident["layers"].get(layer, 0)) + 1
        incident["categories"][clean_category] = int(
            incident["categories"].get(clean_category, 0)) + 1
        error_line = error_type or clean_category
        if error_code:
            error_line += " / " + error_code
        if error_message:
            error_line += " / " + error_message
        requests = ", ".join(incident["request_ids"]) or "-"
        layers = ", ".join("%s=%d" % item for item in incident["layers"].items())
        lines = [
            title,
            "时间：" + datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "模型：" + "%s|%s" % (provider_id, model),
            "层级：" + layer,
            "会话：" + session,
        ]
        if include_sender and event is not None:
            try:
                sender = str(event.get_sender_id() or "")
            except Exception:
                sender = ""
            if sender:
                lines.append("发送者：" + safe_excerpt(sender, 64))
        lines += [
            "错误：" + error_line,
            "请求：" + requests,
            "incident：" + incident["id"],
        ]
        hint = MODEL_CONFIG_HINT.get(hint_key) or MODEL_CONFIG_HINT.get(layer)
        if hint:
            lines.append("配置项：" + hint)
        lines.append("处理建议：请手动在对应配置中检查或更换该模型；也可以让 Bot 协助切换、修复后重试。")
        if incident["count"] > 1:
            lines.append("汇聚：120秒内 %d 次；层级 %s" % (incident["count"], layers))
        # 同一 session + 上游 + 600 秒只提醒一次；120 秒内的后续失败只累加。
        claim_key = "incident|%s|%s" % (provider_id, sess_key)
        return await self.notify(
            event=event, platform_id=platform_id, at=now, message="\n".join(lines),
            claim_key=claim_key, window_seconds=INCIDENT_THROTTLE,
            include_context=False, force=force)

    async def model_recovered(self, provider_id="", model="", event=None):
        """一次成功调用后清除同一模型的全部错误类别/incident 节流。"""
        row = event.get_extra(KEY) if event is not None else None
        row = row if isinstance(row, dict) else {}
        provider_id, model = normalize_identity(
            provider_id or row.get("provider_id") or "",
            model or row.get("model") or "")
        provider_id, model = router_identity(self.plugin, provider_id, model)
        provider_id, model = provider_id[:120] or "-", model[:160] or "-"
        identity = "%s|%s" % (provider_id, model)
        session = session_key(event)
        self.incidents.pop("%s|%s" % (provider_id, session), None)
        await self.storage_call(
            self.store.reset_prefix, "modelfault|%s|" % identity)
        return await self.storage_call(
            self.store.reset_prefix, "incident|%s|" % provider_id)

    async def notify(self, *, event=None, platform_id="", at=None, message=None,
                     fallback=False, force=False, kind="outage",
                     claim_key=None, window_seconds=None, include_context=True):
        # 主回复兜底/内容校验告警可独立触发，但仍共用管理员、平台与持久限频。
        if kind == "content_validation" and not self.plugin.config.get(
                "content_validation_alert_enabled", True):
            return 0
        enabled = force or self.enabled or (fallback and self.plugin.config.get(
            "reply_fallback_enabled", False) is True)
        if self.closed or not enabled:
            return 0
        admins = self.admins()
        if not admins:
            self.notification = "missing_admin_qq"
            self.plugin.logger.warning("[LivingHello] 未配置有效管理员 QQ，断线提醒仅保留状态。")
            return 0
        if event is not None:
            platform_id = self.plugin._notification_platform_id(event)
        if not platform_id or not re.fullmatch(r"[\w.-]{1,128}", platform_id):
            self.notification = "missing_platform"
            return 0
        # 只在 QQ/OneBot 平台构造原生 QQ @，不把 QQ 号映射为其他平台用户。
        if event is not None:
            try:
                platform_name = str(event.get_platform_name() or "").lower()
            except Exception:
                platform_name = platform_id.lower()
            if not any(word in platform_name for word in ("aiocqhttp", "onebot", "qq", "napcat")):
                self.notification = "unsupported_platform"
                return 0
        elif not any(word in platform_id.lower() for word in ("onebot", "qq", "napcat", "aiocqhttp")):
            self.notification = "unsupported_platform"
            return 0
        now = self.clock() if at is None else float(at)
        claim = claim_key or kind
        window = (self.window_seconds(kind) if window_seconds is None
                  else max(1.0, float(window_seconds)))
        if not await self.storage_call(
                self.store.claim_kind, now, window, claim):
            self.notification = "throttled" if self.store.health == "ready" else "storage_unavailable"
            return 0
        self.claimed_at = now
        category = str(self.summary.get("category", "model_reply_missing"))
        text = message or ("【LivingHello 回复异常】\n原因：" +
                           ERROR_LABELS.get(category, category))
        if event is not None and include_context:
            group = str(event.get_group_id() or "")
            text += "\n来源：" + ("群 " + safe_excerpt(group, 32) if group else "私聊")
            rid = str(event.get_extra("_livinghello_request_id") or "")
            if rid:
                text += "\n请求编号：" + rid
            mid = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
            if mid:
                text += "\n消息编号：" + safe_excerpt(mid, 64)
            if group:
                text += "\n消息摘录：" + (safe_excerpt(getattr(event, "message_str", "")) or "[媒体消息]")
            row = event.get_extra(KEY) or {}
            if row.get("model"):
                label = "报错时模型" if row.get("provider_evidence") == "native_error_runner" else "本轮起始模型"
                text += "\n" + label + "：" + row["model"]
            text += "\n可在“最近判断”搜索请求编号查看详情。"
        routes = [f"{platform_id}:FriendMessage:{admin}" for admin in admins]
        count = 0
        for route in routes:
            # 私聊管理员，纯文本通知，不带原群引用或群内 @。
            chain = MessageChain()
            chain.chain = [Plain(text)]
            try:
                result = await asyncio.wait_for(
                    self.plugin.context.send_message(route, chain), timeout=10)
                count += int(send_accepted(result))
            except Exception:
                pass  # 未知发送保持本轮已认领，禁止自动重发。
        self.notification = "sent" if count == len(routes) else "send_unknown"
        return count

    async def classifier_recovered(self, probe_started: float) -> bool:
        """成功探测只恢复对应的旧判断故障，不覆盖更新故障或其他发送层故障。"""
        if (self.closed or isinstance(probe_started, bool)
                or not isinstance(probe_started, (int, float))
                or not math.isfinite(probe_started)):
            return False
        async with self.state_lock:
            failed_at = self.summary.get("failed_at")
            if (self.summary.get("state") != "failed"
                    or self.summary.get("layer") != "classifier"
                    or not isinstance(failed_at, (int, float))
                    or failed_at > probe_started):
                return False
            updated = {**self.summary, "state": "healthy",
                       "recovered_at": self.clock(), "recovery_source": "classifier_probe"}
            await self.storage_call(self.store.save, updated)
            if self.store.health != "ready":
                return False
            self.summary = updated
            return True

    def snapshot(self):
        return {**self.summary, "monitoring": len(self.active),
                "notification": self.notification, "storage": self.store.health,
                "admins": self.admins(),
                "reminder_minutes": max(1, int(self.window_seconds() // 60)),
                "reminder_remaining_seconds": (
                    max(0, math.ceil(self.window_seconds() - (self.clock() - self.claimed_at)))
                    if self.claimed_at is not None else 0)}

    async def close(self):
        self.closed = True
        # 不取消真实 pipeline；重载自身的 observer 和发送任务即可。
        tasks = [t for t in self.tasks if t is not asyncio.current_task() and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.active.clear()
