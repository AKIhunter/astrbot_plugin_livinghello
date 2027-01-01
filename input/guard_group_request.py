"""Let Core own group conversations; expose only verified history under member blocks."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections import OrderedDict, deque
from functools import partial

try:
    from ..gate.guard_message_policy import QQ_PLATFORMS, event_source, quote_group_matches, quote_readable
except ImportError:
    from gate.guard_message_policy import QQ_PLATFORMS, event_source, quote_group_matches, quote_readable

KEY = "_livinghello_group_request"
NATIVE_KEY = "_livinghello_native_group_request"
OWNER_KEY = "_livinghello_group_request_owner"
PRIVATE_TURN = "_livinghello_private_group_turn"
MAX_ROUND_CHARS = 32000
MAX_ROUNDS = 4
MAX_SCOPES = 128


def value(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def serialized(message):
    return message.model_dump() if hasattr(message, "model_dump") else message


def saved_messages(rows):
    """Both supported hosts: serialize durable parts, never temporary state."""
    rows = [m for m in rows if not value(m, "_no_save", False)]
    if rows and not isinstance(rows[0], dict):
        from astrbot.core.agent import message as native
        dump = getattr(native, "dump_messages", None)
        if dump is None:
            dump = native.dump_messages_with_checkpoints
        rows = dump(rows)
    result = copy.deepcopy([m for m in rows if value(m, "role") != "_checkpoint"])
    for row in result:
        if isinstance(row.get("content"), list):
            row["content"] = [p for p in row["content"] if not value(p, "_no_save", False)]
    return result


def loaded_messages(rows):
    from astrbot.core.agent import message as native
    load = getattr(native, "load_messages", None)
    if load is None:
        load = native.bind_checkpoint_messages
    return load(rows)


class GroupRequests:
    def __init__(self, plugin):
        self.plugin = plugin
        self.history = OrderedDict()
        self.bindings = {}
        self.pending = {}
        self.closed = False

    def create(self, event, prompt):
        # Do not call new_conversation here: Core must serialize first creation
        # together with ordinary @/wake requests, not just with our own handlers.
        request = event.request_llm(prompt=prompt)
        event.set_extra(KEY, {"request": request, "prompt": prompt, "phase": "created"})
        return request

    def handoff(self, event):
        """Called at the waiting boundary, before Core opens the native session."""
        state = event.get_extra(KEY)
        if self.closed:
            return
        get_config = getattr(self.plugin.context, "get_config", None)
        config = get_config(umo=event.unified_msg_origin) if callable(get_config) else {}
        if config.get("agent", {}).get("runtime", "astrbot") != "astrbot":
            return
        if state is None:
            if event.get_extra("provider_request") is None:
                event.set_extra(NATIVE_KEY, True)
                event.set_extra(OWNER_KEY, asyncio.current_task())
                # Direct wakes keep Core's prompt, mentions and media. Hide only
                # explicitly foreign quotes until Core finishes collecting input.
                from astrbot.api.message_components import Reply
                original = getattr(getattr(event, "message_obj", None), "message", None)
                if original:
                    filtered = [c for c in original if not isinstance(c, Reply)
                                or quote_group_matches(event, getattr(c, "group_id", None))]
                    if len(filtered) != len(original):
                        state = {"phase": "filtered", "components": original}
                        event.set_extra(KEY, state)
                        event.message_obj.message = filtered
                        self._schedule_restore(event, state)
            return
        if state["phase"] != "created":
            return
        if event.get_extra("provider_request") is not state["request"]:
            return  # Another plugin's explicit request is not ours to reinterpret.
        prefix = config.get("provider_settings", {}).get("wake_prefix", "")
        for wake in config.get("wake_prefix", []):
            if prefix.startswith(wake):
                prefix = prefix[len(wake):]
        state.update(phase="native", body=event.message_str,
                     components=event.message_obj.message,
                     consumed_prefix=event.get_extra("_consumed_provider_prefix"))
        # The explicit yield already entered Core. Removing only our own request
        # makes the runtime load persona/history and create its native writer.
        event.set_extra("provider_request", None)
        event.set_extra(NATIVE_KEY, True)
        event.set_extra(OWNER_KEY, asyncio.current_task())
        event.message_str = prefix + state["prompt"]
        from astrbot.api.message_components import Plain, Reply
        quote = next((component for component in state["components"] or ()
                      if isinstance(component, Reply)), None)
        components = [Plain(state["prompt"])]
        if self._handoff_quote_allowed(event, quote):
            components.append(quote)
        event.message_obj.message = components
        self._schedule_restore(event, state)

    def _schedule_restore(self, event, state):
        task = asyncio.current_task()
        state["owner"] = task
        state["restore"] = partial(self.restore, event)
        self.pending[id(event)] = event
        if task is not None:
            task.add_done_callback(state["restore"])

    def _handoff_quote_allowed(self, event, quote):
        """Keep only a policy-approved current quote for Core input assembly."""
        if quote is None or self.private(event):
            return False
        sender_id = str(getattr(quote, "sender_id", "") or "").strip()
        if not sender_id or sender_id.casefold() in {"0", "none", "null"}:
            return False
        try:
            return quote_readable(self.plugin._policy(), event, quote)
        except Exception:
            return False

    def restore(self, event, _finished=None):
        state = event.get_extra(KEY)
        if not state or "components" not in state:
            return
        event.message_obj.message = state.pop("components")
        if state["phase"] == "filtered":
            event.set_extra(KEY, None)
        else:
            event.message_str = state.pop("body")
            event.set_extra("_consumed_provider_prefix", state.pop("consumed_prefix"))
        self.pending.pop(id(event), None)
        owner = state.pop("owner", None)
        callback = state.pop("restore", None)
        if owner is not None and callback is not None:
            owner.remove_done_callback(callback)

    def prepared(self, event, request):
        state = event.get_extra(KEY)
        ours = state is not None and state["phase"] == "native"
        if not ours and event.get_extra(NATIVE_KEY) is not True:
            return
        if ours or (state and state["phase"] == "filtered"):
            self.restore(event)
        conversation = getattr(request, "conversation", None)
        if (self.closed or conversation is None
                or getattr(conversation, "user_id", None) != event.unified_msg_origin
                or event.get_extra("provider_request") is not request):
            event.set_extra(NATIVE_KEY, None)
            # Failing closed is preferable to silently losing persona/history.
            if ours:
                state["phase"] = "rejected"
                event.stop_event()
            return
        # MainAgentSession publishes this exact request only for a non-explicit
        # turn. _default_event_prompt is NOT an ownership marker: Core consumes
        # that formatting flag before OnLLMRequestEvent is dispatched.
        event.set_extra(NATIVE_KEY, request)
        if ours:
            # Core already collected the staged prompt and may have wrapped it
            # in the user's prompt_prefix template or mention display text.
            state.update(phase="prepared", request=request)
            event.set_extra("_livinghello_group_conversation_id", conversation.cid)

    def private(self, event):
        policy = self.plugin._policy()
        return bool(event.get_group_id() and policy.lists_enabled
                    and policy.values["message_blacklist_qq"]
                    and event_source(event)["platform"] in QQ_PLATFORMS)

    def scope(self, event, request):
        cid = value(value(request, "conversation"), "cid")
        resolver = getattr(self.plugin.context, "get_config", None)
        config = resolver(umo=event.unified_msg_origin) if callable(resolver) else {}
        personas = getattr(getattr(self.plugin.context, "persona_manager", None), "personas_v3", [])
        identity = hashlib.sha256(json.dumps({
            "persona": event.get_extra("_trace_persona_id"),
            "config": config.get("agent", config.get("agent_runner", {})),
            "definitions": personas,
        }, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        return (str(event.unified_msg_origin), str(cid), self.plugin._policy().revision,
                identity) if cid else None

    def bind(self, event, runner):
        """Keep canonical history intact; filter both provider and compression paths."""
        if not self.private(event):
            return True
        # Never reinterpret another plugin's explicit contexts or a subagent.
        request = getattr(runner, "req", None)
        if (event.get_extra(NATIVE_KEY) is None or event.get_extra(NATIVE_KEY) is not request
                or value(value(value(runner, "run_context"), "context"), "is_subagent", False)):
            return True
        if self.closed or runner is None:
            return self._stop(event, runner)
        if id(runner) in self.bindings:
            return True
        scope = self.scope(event, request)
        manager = getattr(runner, "request_context_manager", None)
        owner = event.get_extra(OWNER_KEY)
        sanitize = getattr(runner, "_sanitize_contexts_for_provider", None)
        process = getattr(manager, "process", None)
        messages = getattr(getattr(runner, "run_context", None), "messages", None)
        if (not scope or not callable(sanitize) or not callable(process) or not messages
                or owner is None or owner.done()):
            return self._stop(event, runner)
        # Core can accept follow-ups after publishing its active turn but before
        # on_agent_begin installs our steer gate. Resolve those as unconsumed so
        # their original pipelines resume independent admission, rather than
        # feeding unchecked text/quotes into this turn and its safe cache.
        pending = getattr(runner, "_pending_follow_ups", None)
        if pending:
            reject = getattr(runner, "_resolve_unconsumed_follow_ups", None)
            if not callable(reject):
                return self._stop(event, runner)
            reject()
        # Native history has no trustworthy author IDs. Only the last/current
        # user round and same-policy turns verified by this service are exposed.
        start = next((i for i in range(len(messages) - 1, -1, -1)
                      if value(messages[i], "role") == "user"), None)
        if start is None:
            return self._stop(event, runner)
        current = messages[start]
        current_data = copy.deepcopy(serialized(current))
        # A /reset keeps the cid. Reuse only rounds still present in the fresh
        # native snapshot, so deleted/edited/compacted history is not resurrected.
        previous = self.history.get(scope)
        if previous:
            native = saved_messages(messages[:start])
            native_keys = [json.dumps(m, sort_keys=True, default=str) for m in native]
            kept = deque(maxlen=MAX_ROUNDS)
            for turn in previous:
                keys = [json.dumps(m, sort_keys=True, default=str) for m in turn]
                if any(native_keys[i:i + len(keys)] == keys
                       for i in range(len(native_keys) - len(keys) + 1)):
                    kept.append(turn)
            if kept:
                self.history[scope] = kept
            else:
                self.history.pop(scope, None)
        binding = dict(event=event, request=request, runner=runner, scope=scope,
                       current=current, sanitize=sanitize, process=process,
                       manager=manager, sanitize_local="_sanitize_contexts_for_provider" in vars(runner),
                       process_local="process" in vars(manager))

        def project(rows):
            if (self.closed or self.scope(event, request) != scope
                    or self.plugin._policy_send_reason(event)
                    or not self.plugin._event_policy(event)["read_allowed"]):
                self._stop(event, runner)
                raise RuntimeError("Group history authorization changed")
            index = next((i for i, m in enumerate(rows) if m is current), None)
            # Core's skills-like re-query serializes the same prefix. Accept that
            # exact position, not a text search which could match an older user.
            if (index is None and len(rows) > start
                    and serialized(rows[start]) == current_data):
                index = start
            if index is None:
                # Never return unchecked history when another plugin replaces it.
                self._stop(event, runner)
                raise RuntimeError("Current group turn is no longer identifiable")
            system = [rows[0]] if value(rows[0], "role") == "system" else []
            safe = copy.deepcopy([m for turn in self.history.get(scope, ()) for m in turn])
            if safe and not isinstance(rows[index], dict):
                safe = loaded_messages(safe)
            return system + safe + list(rows[index:])

        def filtered(rows):
            return sanitize(project(rows))

        async def uncompressed(rows, *args, **kwargs):
            # A remote summarizer must never receive the unfiltered native log.
            # The send view is already bounded; return the original log so Core's
            # writer cannot mistake a privacy projection for a history deletion.
            project(rows)
            return rows

        try:
            runner._sanitize_contexts_for_provider = filtered
            manager.process = uncompressed
        except (AttributeError, TypeError):
            if getattr(runner, "_sanitize_contexts_for_provider", None) is filtered:
                self._restore(runner, "_sanitize_contexts_for_provider", sanitize,
                              binding["sanitize_local"])
            return self._stop(event, runner)
        binding.update(filtered=filtered, uncompressed=uncompressed, owner=owner,
                       cleanup=partial(self._owner_done, runner))
        self.bindings[id(runner)] = binding
        event.set_extra(PRIVATE_TURN, runner)
        # on_agent_begin runs in a short-lived AgentEventStream producer for
        # step one, NOT the request/turn task. Retain the boundary across tools.
        owner.add_done_callback(binding["cleanup"])
        return True

    def _owner_done(self, runner, _task):
        self.release(runner)

    def retry_contexts(self, event, request, contexts):
        """ReasoningRetry calls a provider directly, outside the native runner."""
        if event.get_extra(NATIVE_KEY) is not request or not self.private(event):
            return contexts
        scope = self.scope(event, request)
        if (self.closed or not scope or self.plugin._policy_send_reason(event)
                or not any(b["event"] is event and b["request"] is request
                           and b["scope"] == scope for b in self.bindings.values())):
            raise RuntimeError("Group retry history authorization changed")
        # That API takes the current prompt separately. Do not include the native
        # old contexts or replay the current tool round as a second user prompt.
        return copy.deepcopy([m for turn in self.history.get(scope, ()) for m in turn])

    def finish(self, event, run_context, response):
        runner = next((b["runner"] for b in self.bindings.values() if b["event"] is event), None)
        if runner is None:
            return
        binding = self.bindings[id(runner)]
        try:
            self._remember(event, runner, binding, run_context, response)
        finally:
            self.release(runner)

    def _remember(self, event, runner, binding, run_context, response):
        scope = binding["scope"]
        if (not self.closed and response is not None
                and value(response, "role", "assistant") == "assistant"
                and not getattr(run_context, "run_end_reason", "") in {"cancelled", "error"}
                and not event.get_extra("_livinghello_delivery_blocked")
                and not event.get_extra("_livinghello_intentional_silence")
                and self.scope(event, runner.req) == scope
                and not self.plugin._policy_send_reason(event)
                and self.plugin._event_policy(event)["read_allowed"]):
            messages = run_context.messages
            index = next((i for i, m in enumerate(messages) if m is binding["current"]), None)
            if index is not None:
                rows = messages[index:]
                rows = saved_messages(rows)
                if (rows and value(rows[-1], "role") == "assistant"
                        and not value(rows[-1], "tool_calls")
                        and len(json.dumps(rows, default=str)) <= MAX_ROUND_CHARS):
                    # Whole rounds are retained, never orphaned tool messages.
                    rounds = self.history.setdefault(scope, deque(maxlen=MAX_ROUNDS))
                    rounds.append(rows)
                    self.history.move_to_end(scope)
                    while len(self.history) > MAX_SCOPES:
                        self.history.popitem(last=False)
    def release(self, runner):
        binding = self.bindings.pop(id(runner), None)
        if not binding:
            return
        binding["owner"].remove_done_callback(binding["cleanup"])
        if binding["event"].get_extra(PRIVATE_TURN) is runner:
            binding["event"].set_extra(PRIVATE_TURN, None)
        for obj, name, original, local, wrapper in (
            (runner, "_sanitize_contexts_for_provider", binding["sanitize"],
             binding["sanitize_local"], binding["filtered"]),
            (binding["manager"], "process", binding["process"],
             binding["process_local"], binding["uncompressed"]),
        ):
            if getattr(obj, name, None) is not wrapper:
                continue
            self._restore(obj, name, original, local)
        # HistoryView was installed before this outer privacy boundary. Unwind
        # it after ours even when task cancellation skips on_agent_done.
        view = getattr(self.plugin, "history_view", None)
        if view is not None:
            view.release(runner)

    @staticmethod
    def _restore(obj, name, original, local):
        if local:
            setattr(obj, name, original)
        else:
            delattr(obj, name)

    @staticmethod
    def _stop(event, runner):
        event.stop_event()
        stop = getattr(runner, "request_stop", None)
        if callable(stop):
            stop()
        return False

    def close(self):
        self.closed = True
        for event in list(self.pending.values()):
            self.restore(event)
            event.stop_event()
        for binding in list(self.bindings.values()):
            self._stop(binding["event"], binding["runner"])
            self.release(binding["runner"])
        self.history.clear()
