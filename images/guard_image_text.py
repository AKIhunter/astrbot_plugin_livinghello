"""Text requests for deferred image prompts; never enter the main chat pipeline."""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import copy
import hashlib
import inspect
import json
import logging
import sqlite3
import time

try:
    from ..integrations.guard_native_settings import route_main_provider_id
    from ..integrations.guard_router_connections import CHAT_TYPES
except ImportError:
    from integrations.guard_native_settings import route_main_provider_id
    from integrations.guard_router_connections import CHAT_TYPES

LEGACY = "@legacy"
# 推理模型（deepseek-v4.x 等）的思考 token 同样计入 max_tokens。实测旧值 500 下
# 思考可吃掉 338~485 token，正文被 finish_reason=length 截断，甚至空回复触发
# prompt_text_result_unknown。运维已要求按“生成诉求优先、token 管够”放开输出预算；
# 多 API 路由代码把可配置上限硬夹在 131072，因此 LH 侧也取到该天花板。max_tokens
# 是单次输出天花板，不是上下文窗口；正常改词稿只有几百 token，真正的耗时刹车仍是
# TIMEOUT。_binding 继续取 min(本值, 路由/服务商配置上限)，不越过运维设置。
MAX_OUTPUT_TOKENS = 131072
MAX_INPUT_BYTES = 32768
TIMEOUT = 30
ANSWER_RETENTION = 8 * 86400
# 改词/起稿请求：出错直接重试，只有拿到有效返回才算一次使用。
REQUEST_ATTEMPTS = 3
FALLBACK_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 0.4
# 降级到主模型后，后台复查配置的提示词模型是否恢复。
PROBE_DELAY_SECONDS = 15.0
PROBE_INTERVAL_SECONDS = 300.0
PROBE_TIMEOUT_SECONDS = 20.0

module_logger = logging.getLogger("LivingHello.image_text")


class PromptTextUnavailable(Exception):
    pass


def _finish_reason(response):
    """Best-effort extraction of the wire finish_reason (dict or SDK object)."""
    raw = getattr(response, "raw_completion", None)
    try:
        choices = raw.get("choices") if isinstance(raw, dict) else getattr(raw, "choices", None)
        if choices:
            first = choices[0]
            return first.get("finish_reason") if isinstance(first, dict) \
                else getattr(first, "finish_reason", None)
    except Exception:
        return None
    return None


def _response_diagnostics(response):
    """Best-effort wire evidence for a reply that failed LH validation."""
    bits = ["role=%r" % getattr(response, "role", None),
            "text_len=%d" % len(getattr(response, "completion_text", None) or "")]
    usage = getattr(response, "usage", None)
    if usage is not None:
        bits.append("usage=%r" % (usage,))
    finish = _finish_reason(response)
    if finish:
        bits.insert(0, "finish_reason=%s" % finish)
    return " ".join(bits)


def _log_failure(settings, exc, response=None):
    """Record the real cause without changing the stable reason code callers match on."""
    detail = getattr(exc, "detail", None)
    if detail:
        message = "改词请求失败：%s" % detail
    else:
        message = "改词请求异常：%s.%s: %s" % (
            type(exc).__module__, type(exc).__name__, exc)
    if response is not None:
        message += " | " + _response_diagnostics(response)
    plugin = getattr(settings, "plugin", None)
    plugin_logger = getattr(plugin, "logger", None)
    if plugin_logger is not None:
        try:
            plugin_logger.warning("[LivingHello] " + message)
            return
        except Exception:
            pass
    module_logger.warning("%s", message, exc_info=True)


def _binding(provider):
    """Only use providers whose wire output and replay behavior we can bound."""
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

    output, input_chars = MAX_OUTPUT_TOKENS, MAX_INPUT_BYTES
    node_prompt = ""
    config = getattr(provider, "provider_config", {}) or {}
    if config.get("enable") is False or config.get("api_type", "chat") not in CHAT_TYPES:
        return None
    if type(provider).__name__ == "MultiApiRouterProvider":
        slot = getattr(provider, "pinned_slot", 0)
        if getattr(provider, "router_mode", "") == "standalone":
            # 新版散节点不使用 pinned_slot；它本身只有一个固定上游。
            upstream = provider.upstreams[0] if len(provider.upstreams) == 1 else None
            if upstream is not None:
                node_prompt = getattr(upstream, "system_prompt", "") or ""
                if not isinstance(node_prompt, str):
                    return None
        else:
            upstream = next((u for u in provider.upstreams if u.slot == slot), None) if slot else None
        if upstream is None or upstream.api_type not in CHAT_TYPES:
            return None
        ceiling = getattr(provider, "max_output_tokens", output)
        input_ceiling = getattr(provider, "max_input_chars", input_chars)
        if type(ceiling) is not int or ceiling < 1 or type(input_ceiling) is not int or input_ceiling < 1:
            return None
        output, input_chars, provider = min(output, ceiling), input_ceiling, upstream.client
    if type(provider) is not ProviderOpenAIOfficial:
        return None
    model = provider.get_model()
    if (not isinstance(model, str) or not model.strip() or not provider.api_keys
            or not callable(getattr(provider.client, "with_options", None))):
        return None
    return provider, output, input_chars, node_prompt


def _supported(provider):
    try:
        return _binding(provider)
    except (ImportError, AttributeError, TypeError, ValueError):
        return None


def _request(binding, *, max_output_tokens=None):
    live, output, _, _ = binding
    provider = copy.copy(live)
    provider.provider_config = dict(live.provider_config)
    # extra_body takes precedence at the wire: do not inherit messages, tools or n.
    original = provider.provider_config.get("custom_extra_body")
    extra = {key: original[key] for key in (
        "temperature", "top_p", "top_k", "min_p", "presence_penalty",
        "frequency_penalty", "repetition_penalty", "seed",
    ) if isinstance(original, dict) and key in original}
    budget = output if max_output_tokens is None else min(output, max_output_tokens)
    extra.update(max_tokens=budget, n=1)
    if "qwen" in provider.get_model().lower():
        extra.update(enable_thinking=False, chat_template_kwargs={"enable_thinking": False})
    provider.provider_config["custom_extra_body"] = extra
    provider.client = live.client.with_options(max_retries=0, timeout=TIMEOUT)
    provider.api_keys = live.api_keys[:1]

    async def no_retry(error, *args, **kwargs):
        failure = PromptTextUnavailable("prompt_text_result_unknown")
        failure.detail = "上游模型调用失败且不重试：%s.%s: %s" % (
            type(error).__module__, type(error).__name__, error) if error is not None \
            else "上游模型调用失败且不重试"
        raise failure from None

    provider._handle_api_error = no_retry
    return provider


def _prompt_payload(data, instruction, char_limit):
    """仅压缩调用视图，持久记录保留原文，优先保留本轮目标和最近的失败。"""
    view = dict(data)
    keys = ("attempt_history", "previous_proposals", "previous_attempts", "repair_history")
    def dump():
        return json.dumps(view, ensure_ascii=False, separators=(",", ":"))
    def fits(value):
        return (len(instruction) + len(value) <= char_limit
                and len((instruction + value).encode()) + 256 <= MAX_INPUT_BYTES)
    payload = dump()
    if fits(payload):
        return payload
    for key in keys:
        records = view.get(key)
        if not isinstance(records, list) or not records:
            continue
        view[key] = [dict(item) if isinstance(item, dict) else item for item in records]
        for item in view[key][:-1]:
            if isinstance(item, dict) and len(str(item.get("prompt", ""))) > 100:
                item["prompt"] = str(item["prompt"])[:96] + "…"
    payload = dump()
    while not fits(payload):
        key = max(keys, key=lambda k: len(view[k]) if isinstance(view.get(k), list) else 0)
        if not isinstance(view.get(key), list) or len(view[key]) <= 1:
            raise PromptTextUnavailable("prompt_text_input_limit")
        view[key].pop(0)
        view["omitted_history_entries"] = view.get("omitted_history_entries", 0) + 1
        payload = dump()
    return payload


class ImagePromptText:
    def __init__(self, settings):
        self.settings = settings
        self.context = settings.context
        self._inflight = set()
        self._probe_task = None
        self.degraded = False
        self.primary_id = ""
        self.primary_model = ""
        self.fallback_id = ""
        self.fallback_model = ""
        self.failure = {}

    @contextmanager
    def _connect(self):
        if not self.settings.ledger:
            raise OSError("prompt_text_ledger_unavailable")
        with closing(sqlite3.connect(self.settings.ledger, timeout=5)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS prompt_text_migration "
                       "(id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS prompt_text_calls "
                       "(request_id TEXT PRIMARY KEY, day TEXT NOT NULL, created REAL NOT NULL, answer TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS prompt_text_call_days ON prompt_text_calls(day)")
            db.execute("CREATE INDEX IF NOT EXISTS prompt_text_answer_age ON prompt_text_calls(created) "
                       "WHERE answer IS NOT NULL")
            yield db

    def targets(self):
        manager = getattr(self.context, "provider_manager", None)
        registered = getattr(manager, "inst_map", None)
        if isinstance(registered, dict):
            entries = registered.items()
        else:
            getter = getattr(self.context, "get_all_providers", None)
            entries = (((getattr(p, "provider_config", {}) or {}).get("id"), p)
                       for p in (getter() if callable(getter) else []))
        targets = []
        for pid, provider in entries:
            if not isinstance(pid, str) or not pid or pid == LEGACY:
                continue
            binding = _supported(provider)
            if binding:
                config = provider.provider_config
                targets.append(dict(id=pid, display=str(config.get("display_name") or pid),
                                    model=binding[0].get_model()))
        return targets

    def _legacy(self, read_legacy=None):
        with self._connect() as db:
            row = db.execute("SELECT payload FROM prompt_text_migration WHERE id=1").fetchone()
            if row or read_legacy is None:
                return json.loads(row[0]) if row else None
            # This callback only reads effective LE settings; never runs a model.
            old = read_legacy()
            if not isinstance(old, dict):
                return None
            ids = [old.get(key, "") for key in ("closing", "general", "fallback")]
            if any(not isinstance(pid, str) or len(pid) > 200 or pid == LEGACY for pid in ids):
                return None
            snap = dict(zip(("closing", "general", "fallback"), ids))
            db.execute("INSERT OR IGNORE INTO prompt_text_migration VALUES (1,?)", (json.dumps(snap),))
            row = db.execute("SELECT payload FROM prompt_text_migration WHERE id=1").fetchone()
            return json.loads(row[0])

    def usage(self):
        selector = self.settings.values["prompt_text_provider_id"]
        legacy = self._legacy()
        with self._connect() as db:
            used = db.execute(
                "SELECT count(*) FROM prompt_text_calls WHERE day=? AND answer IS NOT NULL",
                (self.settings.today(),)).fetchone()[0]
        return dict(used=used,
                    migration_pending=selector == LEGACY and legacy is None,
                    legacy_providers=[legacy[k] for k in ("closing", "general", "fallback")
                                      if legacy[k]] if selector == LEGACY and legacy else [],
                    follows_session=(selector == LEGACY and legacy is not None
                                    and not (legacy["closing"] or legacy["general"])))

    async def _candidate(self, route, selector, legacy):
        return (await self._resolve(route, selector, legacy))[1]

    async def _resolve(self, route, selector, legacy):
        """返回 (实际选择的 provider_id, binding)；没有可用模型抛 prompt_text_model_unavailable。"""
        ids = [selector] if selector != LEGACY else [legacy["closing"], legacy["general"]]
        if selector == "":
            try:
                ids = [route_main_provider_id(self.context, route)]
            except Exception:
                # 配置读取失败不等于主模型留空，不能换用会话模型。
                raise PromptTextUnavailable("prompt_text_model_unavailable") from None
        if not any(ids):
            getter = getattr(self.context, "get_current_chat_provider_id", None)
            if callable(getter):
                try:
                    current = getter(route)
                    ids.append(await current if inspect.isawaitable(current) else current)
                except Exception:
                    pass  # The optional, migrated fallback is still eligible.
        if selector == LEGACY:
            ids.append(legacy["fallback"])
        lookup = getattr(self.context, "get_provider_by_id", None)
        if not callable(lookup):
            manager = getattr(self.context, "provider_manager", None)
            lookup = getattr(manager, "get_provider_by_id", None)
        if callable(lookup):
            for pid in dict.fromkeys(p for p in ids if isinstance(p, str) and p):
                try:
                    provider = lookup(pid)
                    binding = _supported(await provider if inspect.isawaitable(provider) else provider)
                except Exception:
                    continue
                if binding:
                    return pid, binding
        raise PromptTextUnavailable("prompt_text_model_unavailable")

    @staticmethod
    def _saved(db, key):
        row = db.execute("SELECT answer,created FROM prompt_text_calls WHERE request_id=?",
                         (key,)).fetchone()
        # 旧版失败占位行（answer 为空）不再阻塞重试；只有成功返回的答案才可复用。
        if row and row[0] is not None and row[1] >= time.time() - ANSWER_RETENTION:
            return row[0]
        return None

    def _note_degraded(self, primary, fallback, error):
        pid, model = primary
        fpid, fmodel = fallback if fallback else ("", "")
        self.degraded = True
        self.primary_id, self.primary_model = pid, model
        self.fallback_id, self.fallback_model = fpid, fmodel
        self.failure = {**(error or {})}
        log = getattr(getattr(self.settings, "plugin", None), "logger", None) or module_logger
        try:
            log.warning(
                "[LH-img] 提示词模型连续失败，临时降级主模型 primary=%s|%s fallback=%s|%s error=%s",
                pid, model, fpid or "-", fmodel or "-",
                self.failure.get("error_message") or self.failure.get("error_type") or "-")
        except Exception:
            pass

    def _record_primary_healthy(self):
        if not self.degraded:
            return
        log = getattr(getattr(self.settings, "plugin", None), "logger", None) or module_logger
        try:
            log.warning("[LH-img] 提示词模型已恢复 primary=%s|%s",
                        self.primary_id, self.primary_model)
        except Exception:
            pass
        self.degraded = False
        self.failure = {}

    async def _store_answer(self, key, answer):
        try:
            with self._connect() as db:
                now, day = time.time(), self.settings.today()
                db.execute("UPDATE prompt_text_calls SET answer=NULL WHERE answer IS NOT NULL AND created<?",
                           (now - ANSWER_RETENTION,))
                db.execute("INSERT OR REPLACE INTO prompt_text_calls VALUES (?,?,?,?)",
                           (key, day, now, answer))
        except (sqlite3.Error, OSError, ValueError) as exc:
            log = getattr(getattr(self.settings, "plugin", None), "logger", None) or module_logger
            try:
                log.warning("[LH-img] 提示词使用记录未能保存：%s", type(exc).__name__)
            except Exception:
                pass

    async def _run_binding(self, event, identity, selector, instruction, data, route, *,
                           authorize, attempts):
        """按指定模型尝试至多 attempts 次；返回 (answer, error_info)。"""
        pid, binding = identity
        model = binding[0].get_model()
        node_prompt = binding[3]
        last = None
        for attempt in range(1, attempts + 1):
            if not await authorize():
                raise PromptTextUnavailable("prompt_text_authorization_changed")
            if self.settings.values["prompt_text_provider_id"] != selector:
                raise PromptTextUnavailable("prompt_text_authorization_changed")
            response = None
            try:
                text = f"{instruction}\n\n{node_prompt}" if node_prompt else instruction
                payload = _prompt_payload(data, text, binding[2])
                provider = _request(binding)
                response = await asyncio.wait_for(provider.text_chat(
                    prompt=payload, system_prompt=text, contexts=[], func_tool=None,
                    request_max_retries=1), TIMEOUT)
                answer = getattr(response, "completion_text", None)
                if (getattr(response, "role", None) != "assistant" or not isinstance(answer, str)
                        or not answer.strip() or len(answer.encode("utf-8")) > MAX_INPUT_BYTES):
                    failure = PromptTextUnavailable("prompt_text_result_unknown")
                    failure.detail = "改词返回无效：" + _response_diagnostics(response)
                    raise failure
                if _finish_reason(response) == "length":
                    truncated = PromptTextUnavailable("prompt_text_result_unknown")
                    truncated.detail = "改词正文被输出预算截断（finish_reason=length），残稿不送出图"
                    raise truncated
                return answer, None
            except asyncio.CancelledError:
                raise
            except PromptTextUnavailable as exc:
                if str(exc) != "prompt_text_result_unknown":
                    raise
                _log_failure(self.settings, exc, response)
                last = {"provider_id": pid, "model": model, "error_type": type(exc).__name__,
                        "error_code": "",
                        "error_message": str(getattr(exc, "detail", "") or exc)[:200]}
            except Exception as exc:
                _log_failure(self.settings, exc, response)
                last = {"provider_id": pid, "model": model,
                        "error_type": type(exc).__name__,
                        "error_code": str(getattr(exc, "status_code", "")
                                          or getattr(exc, "status", "") or ""),
                        "error_message": str(exc)[:200]}
            if attempt < attempts:
                log = getattr(getattr(self.settings, "plugin", None), "logger", None) or module_logger
                try:
                    log.warning("[LH-img] 提示词模型请求失败，重试 %d/%d：%s",
                                attempt, attempts, (last or {}).get("error_type") or "-")
                except Exception:
                    pass
                await asyncio.sleep(RETRY_DELAY_SECONDS)
        return None, last

    async def probe_primary(self):
        """向配置的提示词模型发一次轻量探测；返回 (是否正常, 失败信息)。"""
        self.settings.refresh()
        selector = str(self.settings.values.get("prompt_text_provider_id") or "")
        if selector in ("", LEGACY):
            return True, {}
        try:
            pid, binding = await self._resolve("", selector, None)
        except PromptTextUnavailable as exc:
            return False, {"provider_id": selector, "model": "", "error_type": type(exc).__name__,
                           "error_code": "", "error_message": str(exc)}
        model = binding[0].get_model()
        try:
            provider = _request(binding, max_output_tokens=2048)
            response = await asyncio.wait_for(provider.text_chat(
                prompt="ping", system_prompt="只回复 ok", contexts=[], func_tool=None,
                request_max_retries=1), PROBE_TIMEOUT_SECONDS)
            answer = getattr(response, "completion_text", None)
            if getattr(response, "role", None) == "assistant" and isinstance(answer, str) and answer.strip():
                self._record_primary_healthy()
                return True, {}
            return False, {"provider_id": pid, "model": model, "error_type": "EmptyResponse",
                           "error_code": "", "error_message": "提示词模型探测无有效返回"}
        except Exception as exc:
            return False, {"provider_id": pid, "model": model, "error_type": type(exc).__name__,
                           "error_code": str(getattr(exc, "status_code", "")
                                             or getattr(exc, "status", "") or ""),
                           "error_message": str(exc)[:200]}

    async def _alert_primary_fault(self, event, info):
        plugin = getattr(self.settings, "plugin", None)
        factory = getattr(plugin, "_reply_health", None)
        if not callable(factory):
            return
        try:
            try:
                from ..reply.guard_reply_health import error_category
            except ImportError:
                from reply.guard_reply_health import error_category
        except Exception:
            def error_category(_value):
                return "model_execution_error"
        message = str(info.get("error_message") or "")
        category = error_category(" ".join([str(info.get("error_type") or ""), message]))
        detail = ("提示词调整模型连续失败，已临时降级为主对话模型继续完成提示词，"
                  "后台探测该模型仍不可用。请检查提示词调整模型配置（prompt_text_provider_id）。")
        try:
            await factory().model_fault(
                "prompt_text", category, detail=detail, event=event,
                provider_id=str(info.get("provider_id") or ""), model=str(info.get("model") or ""),
                error_type=str(info.get("error_type") or ""),
                error_code=str(info.get("error_code") or ""), error_message=message,
                layer="prompt_text", title="【LivingHello】提示词调整模型异常")
        except Exception:
            pass

    def _schedule_probe(self, event):
        if not self.degraded or self.settings._closed:
            return
        if not callable(getattr(getattr(self.settings, "plugin", None), "_reply_health", None)):
            return
        if self._probe_task is not None and not self._probe_task.done():
            return
        try:
            task = asyncio.create_task(self._probe_loop(event))
        except RuntimeError:
            return
        self._probe_task = task
        self.settings._tasks.add(task)
        task.add_done_callback(self.settings._tasks.discard)

    async def _probe_loop(self, event):
        try:
            await asyncio.sleep(PROBE_DELAY_SECONDS)
            while self.degraded and not self.settings._closed:
                healthy, info = await self.probe_primary()
                if healthy:
                    return
                self.failure = {**self.failure, **info}
                await self._alert_primary_fault(event, info)
                await asyncio.sleep(PROBE_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def complete(self, event, key, instruction, data, *, authorize, read_legacy):
        try:
            with self._connect() as db:
                saved = self._saved(db, key)
            if saved is not None:
                return saved
            self.settings.refresh()
            selector = self.settings.values["prompt_text_provider_id"]
            legacy = self._legacy(read_legacy if selector == LEGACY else None)
            if selector == LEGACY and legacy is None:
                raise PromptTextUnavailable("prompt_text_model_unavailable")
            route = str(event.unified_msg_origin)
            primary = await self._resolve(route, selector, legacy)
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise PromptTextUnavailable("prompt_text_ledger_unavailable") from exc
        if key in self._inflight:
            raise PromptTextUnavailable("prompt_text_result_unknown")
        self._inflight.add(key)
        try:
            answer, error = await self._run_binding(
                event, primary, selector, instruction, data, route,
                authorize=authorize, attempts=REQUEST_ATTEMPTS)
            if answer is not None:
                await self._store_answer(key, answer)
                if self.degraded:
                    self._record_primary_healthy()
                return answer
            if selector in ("", LEGACY):
                raise PromptTextUnavailable("prompt_text_result_unknown")
            primary_info = (primary[0], primary[1][0].get_model())
            fallback = None
            try:
                fallback = await self._resolve(route, "", None)
            except PromptTextUnavailable:
                fallback = None
            if fallback is not None and fallback[0] == primary[0]:
                fallback = None
            fallback_info = ((fallback[0], fallback[1][0].get_model()) if fallback else ("", ""))
            self._note_degraded(primary_info, fallback_info, error or {})
            if fallback is not None:
                answer, ferror = await self._run_binding(
                    event, fallback, selector, instruction, data, route,
                    authorize=authorize, attempts=FALLBACK_ATTEMPTS)
                if answer is not None:
                    await self._store_answer(key, answer)
                    self._schedule_probe(event)
                    return answer
                self.failure = {**self.failure, "fallback_error": ferror or {}}
            self._schedule_probe(event)
            failure = PromptTextUnavailable("prompt_text_result_unknown")
            failure.detail = str((error or {}).get("error_message") or "prompt_text_result_unknown")
            raise failure
        finally:
            self._inflight.discard(key)
