"""发送前内容校验：引号来源与工具回执声明。

只做保守的正则/状态核对；不重写生图状态，不触发重发。
"""
from __future__ import annotations

import re

QUOTE_PATTERNS = (
    re.compile(r"「([^」]{2,})」"),
    re.compile(r"“([^”]{2,})”"),
    re.compile(r'"([^"]{2,})"'),
)
ATTRIBUTION = re.compile(r"(?:你说过|你刚才说|你说|你的原话)[：:，,\s]*")
QUOTE_CLAIM = re.compile(
    r"(?:查完了|查过了|查到了|搜到了|搜过了|确认过了|"
    r"做完了|处理完了|改好了|写好了|设置好了|创建好了|删除了|提交了|登记了|"
    r"发送了|发出去了|发过去了|发你了|发你|送达了|已送达|已经发了|送到了|"
    r"画好了|生成了|出图了|做好了图)"
)
NEGATION = re.compile(r"(?:没|未|还没|不|没有|是否|如果|要是|吗|？|\?)")
FENCED_CODE = re.compile(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?^[ \t]*\1[ \t]*$")
INLINE_CODE = re.compile(r"`[^`\n]+`")


def normalize(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).strip()


def prose_only(text: str) -> str:
    """去掉围栏代码与行内代码：代码里的引号和词语不是聊天引用/完成声明。"""
    value = FENCED_CODE.sub("", str(text or ""))
    return INLINE_CODE.sub("", value)


def quote_violations(text: str, sources) -> list[str]:
    value = prose_only(text)
    source_text = "\n".join(str(item or "") for item in sources)
    normalized_source = normalize(source_text)
    violations = []
    for pattern in QUOTE_PATTERNS:
        for match in pattern.finditer(value):
            quote = normalize(match.group(1))
            if len(quote) >= 2 and quote not in normalized_source:
                violations.append("quote_not_in_source")
    # 有“你说/原话”归因但没有引号：只做提示，不自动改写。
    for match in ATTRIBUTION.finditer(value):
        tail = value[match.end():].lstrip()
        if tail and tail[0] not in "「“‘\"'":
            snippet = normalize(tail[:20])
            if len(snippet) >= 3:
                violations.append("quote_missing")
                break
    return sorted(set(violations))


def claim_violations(text: str, receipts, image_status: str = "") -> list[str]:
    value = prose_only(text)
    if not QUOTE_CLAIM.search(value):
        return []
    # 否定/疑问/条件句不当作完成声明。
    for match in QUOTE_CLAIM.finditer(value):
        start = max(0, match.start() - 12)
        end = min(len(value), match.end() + 6)
        around = value[start:end]
        if NEGATION.search(around):
            continue
        claim = match.group(0)
        category = ("query" if claim in {
            "查完了", "查过了", "查到了", "搜到了", "搜过了", "确认过了"}
            else "send" if claim in {
                "发送了", "发出去了", "发过去了", "发你了", "发你",
                "送达了", "已送达", "已经发了", "送到了"}
            else "generate" if claim in {"画好了", "生成了", "出图了", "做好了图"}
            else "action")
        if category == "send":
            if image_status == "sent" or any(
                    item.get("category") == "send" and item.get("status") == "success"
                    for item in receipts or ()):
                continue
            return ["sent_without_receipt"]
        if category == "generate":
            if image_status in {"generated", "sent"}:
                continue
            return ["generate_without_receipt"]
        if not any(item.get("category") == category and item.get("status") == "success"
                   for item in receipts or ()):
            return ["receipt_missing"]
    return []


def validate(text: str, sources, receipts, image_status: str = "") -> list[str]:
    """旧入口，保留给历史测试；新流程使用 validate_for_mode。"""
    return sorted(set(quote_violations(text, sources)
                      + claim_violations(text, receipts, image_status)))


VALIDATION_MODES = frozenset({"off", "log", "enforce"})


def shadow_quote_violations(text: str, sources) -> list[str]:
    """引号检查只做 shadow 日志，不再参与拦截。"""
    return quote_violations(text, sources)


def validate_for_mode(text: str, sources, receipts, image_status: str = "",
                      mode: str = "log") -> list[str]:
    """新流程：引号类不拦截；回执类按 mode 决定是否报告。"""
    mode = str(mode or "log").strip().lower()
    if mode not in VALIDATION_MODES or mode == "off":
        return []
    return claim_violations(text, receipts, image_status)


def repair_prompt(text: str, violations, sources) -> str:
    source = "\n".join(f"- {str(item)[:300]}" for item in sources if str(item).strip())
    return (
        "你刚才的回复没有通过发送前校验。"
        f"问题类型：{', '.join(violations)}。\n"
        "只修正这些问题，不要改变原意、不要新增事实：\n"
        "1) 如果引用了对方的话，必须只引用下面提供的原话；原话里没有的内容不要加引号。\n"
        "2) 没有真实工具/发送回执时，不要声称查完、做完、送达或发图。\n"
        "3) 不要调用工具，不要解释校验规则。\n"
        f"可用原话：\n{source or '（无）'}\n"
        f"原回复：\n{text}\n"
        "只输出修正后的回复正文。"
    )


def fallback_prompt(violations) -> str:
    return (
        "你刚才那条回复没有通过发送前校验，不能原样发出。"
        f"问题类型：{', '.join(violations)}。"
        "请严格保持当前人设、关系、上下文和语气，只输出一句很短的现场说明："
        "承认这件事还没确认好/还不确定；不要编造完成、不要声称查完做完送达、"
        "不要引用对方原话、不要调用工具、不要解释校验规则。"
    )


def classify_tool(name: str) -> str:
    value = str(name or "")
    if value == "send_message_to_user" or re.search(r"send|deliver|发送", value):
        return "send"
    if re.search(r"(?:^|_)(?:search|web|browse|fetch|weather)(?:_|$)", value):
        return "query"
    if re.search(r"image|draw|paint|画|图", value):
        return "generate"
    return "action"
