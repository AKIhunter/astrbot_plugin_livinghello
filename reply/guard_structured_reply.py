"""结构化回复：模型只选对象，代码渲染引用/@，不再扫描正文引号。"""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Iterable


def derive_display_name(le_name: Any = None, lm_name: Any = None,
                        nickname: Any = None, user_id: Any = None) -> str:
    """只派生一个显示名，优先级 LE 关系 → LM 记忆 → 昵称 → QQ → 你。"""
    for value in (le_name, lm_name, nickname):
        text = str(value or "").strip()
        if text:
            return text
    uid = str(user_id or "").strip()
    return uid or "你"


@dataclass(frozen=True)
class StructuredReply:
    reply_text: str
    reply_to_message_id: str | None = None
    mention_user_ids: tuple[str, ...] = ()
    structured: bool = False
    error: str = ""


def parse_structured_reply(raw: Any, *, allowed_reply_ids: Iterable[Any] = (),
                           allowed_mention_ids: Iterable[Any] = (),
                           private: bool = True,
                           max_chars: int = 2000) -> tuple[StructuredReply | None, str]:
    """解析模型的结构化 JSON；普通文本原样返回，不强制结构化。"""
    text = str(raw or "").strip()
    if not text:
        return None, "empty"
    if not (text.startswith("{") and text.endswith("}")):
        return StructuredReply(reply_text=text), ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return StructuredReply(reply_text=text), ""
    if not isinstance(data, dict) or "reply_text" not in data:
        return StructuredReply(reply_text=text), ""

    reply_text = str(data.get("reply_text") or "").strip()
    if not reply_text:
        return None, "empty_reply_text"
    if len(reply_text) > max_chars:
        return None, "reply_too_long"

    reply_to = data.get("reply_to_message_id")
    reply_to = str(reply_to).strip() if reply_to not in (None, "") else None
    allowed_reply = {str(item) for item in allowed_reply_ids if str(item)}
    if reply_to and reply_to not in allowed_reply:
        return None, "unknown_reply_to"

    raw_mentions = data.get("mention_user_ids") or []
    if isinstance(raw_mentions, str):
        raw_mentions = [raw_mentions]
    if not isinstance(raw_mentions, list):
        return None, "invalid_mentions"
    allowed_mention = {str(item) for item in allowed_mention_ids if str(item)}
    mentions: list[str] = []
    for item in raw_mentions:
        value = str(item or "").strip()
        if not value:
            continue
        if value not in allowed_mention:
            return None, "unknown_mention"
        if value not in mentions:
            mentions.append(value)
    if private and mentions:
        return None, "mention_in_private"

    return StructuredReply(
        reply_text=reply_text,
        reply_to_message_id=reply_to,
        mention_user_ids=tuple(mentions),
        structured=True,
    ), ""


def extract_reply_text(raw: Any) -> str:
    """从普通文本或 JSON 里取可发送的 reply_text，绝不返回非法 ID。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if not (text.startswith("{") and text.endswith("}")):
        return text
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return text
    if isinstance(data, dict):
        return str(data.get("reply_text") or "").strip()
    return text


def parse_structured_reply_lenient(raw: Any, *, allowed_reply_ids: Iterable[Any] = (),
                                   allowed_mention_ids: Iterable[Any] = (),
                                   private: bool = True,
                                   max_chars: int = 2000) -> tuple[StructuredReply | None, str]:
    """严格解析失败时保留 reply_text，供重试仍失败后退回纯文本。"""
    text = str(raw or "").strip()
    parsed, error = parse_structured_reply(
        text, allowed_reply_ids=allowed_reply_ids,
        allowed_mention_ids=allowed_mention_ids, private=private, max_chars=max_chars,
    )
    if not error:
        return parsed, ""
    reply_text = extract_reply_text(text)
    if reply_text:
        return StructuredReply(reply_text=reply_text, error=error), error
    return None, error


def structured_retry_prompt(error: str, *, allowed_reply_ids: Iterable[Any] = (),
                            allowed_mention_ids: Iterable[Any] = (),
                            original_text: str = "", private: bool = True) -> str:
    """只给错误和合法 ID 集合；不重复工具 schema/说明。"""
    reply_ids = sorted({str(item) for item in allowed_reply_ids if str(item)})
    mention_ids = sorted({str(item) for item in allowed_mention_ids if str(item)})
    mention_rule = "私聊禁止 mention_user_ids，必须为空数组。" if private else \
        "mention_user_ids 只能从允许集合选择；不需要 @ 时用空数组。"
    return (
        "你上一条结构化回复没有通过 ID 校验，不能发送。\n"
        f"错误：{error}\n"
        f"允许的 reply_to_message_id：{reply_ids}\n"
        f"允许的 mention_user_ids：{mention_ids}\n"
        f"{mention_rule}\n"
        "请重新输出 JSON，且只输出 JSON："
        '{"reply_text":"正文","reply_to_message_id":null,"mention_user_ids":[]}。\n'
        "不要解释，不要调用工具，不要引用不存在的 ID。\n"
        "上一版正文（仅供改写，不要照抄 ID）：\n"
        + str(original_text or "")[:800]
    )


def render_structured_reply(reply: StructuredReply, *, reply_cls=None, at_cls=None,
                            plain_cls=None) -> list[Any]:
    """把结构化字段渲染成 AstrBot 组件；不扫描正文。"""
    if reply_cls is None or at_cls is None or plain_cls is None:
        from astrbot.api.message_components import At, Plain, Reply
        reply_cls, at_cls, plain_cls = Reply, At, Plain
    chain: list[Any] = []
    if reply.reply_to_message_id:
        chain.append(reply_cls(id=str(reply.reply_to_message_id)))
    for user_id in reply.mention_user_ids:
        chain.append(at_cls(qq=str(user_id)))
    chain.append(plain_cls(text=reply.reply_text))
    return chain


def allowed_ids_from_event(event: Any) -> tuple[set[str], set[str]]:
    """从消息事件取允许的回复/提及 ID，不额外注入同义字段。"""
    reply_ids: set[str] = set()
    mention_ids: set[str] = set()
    try:
        message = getattr(event, "message_obj", None)
        message_id = getattr(message, "message_id", None)
        if message_id not in (None, ""):
            reply_ids.add(str(message_id))
        sender = getattr(event, "get_sender_id", lambda: "")()
        if sender not in (None, ""):
            reply_ids.add(str(sender))
            mention_ids.add(str(sender))
        self_id = getattr(event, "get_self_id", lambda: "")()
        if self_id not in (None, ""):
            mention_ids.add(str(self_id))
        for component in (getattr(event, "get_messages", lambda: [])() or []):
            cid = getattr(component, "id", None)
            if cid not in (None, ""):
                reply_ids.add(str(cid))
            qq = getattr(component, "qq", None)
            if qq not in (None, "", "all"):
                mention_ids.add(str(qq))
            for target in (getattr(component, "targets", None) or []):
                mention_ids.add(str(target))
    except Exception:
        pass
    for row in (event.get_extra("_livinghello_fragments", ()) or ()):
        if isinstance(row, dict):
            mid = row.get("message_id")
            if mid not in (None, ""):
                reply_ids.add(str(mid))
    return reply_ids, mention_ids
