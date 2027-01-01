"""模型解释用户指代；代码只接受来自真实消息的附件或已确认的成图。"""
import re
import time
from dataclasses import dataclass

from .continuation import CID

SELECTED = "_livinghello_selected_reference"
# 按引用消息 ID 从成图回执找回的引用素材（Candidate），只在当轮事件内有效。
RECOVERED = "_livinghello_recovered_reference"
# 看图模块展开引用链（含引用套引用）时按消息编号回查到的图片：[{url, message_id}]。
QUOTED_IMAGES = "_livinghello_quoted_images"
TTL = 15 * 60
RECENT_ORIGINAL_SECONDS = 10 * 60
RECENT = "_livinghello_recent_private_originals"
POINTS_BACK = re.compile(r"(?:跟|照|按|参照|参考|模仿|仿照|用)(?:着)?(?:这个|这张|这幅|我刚发的)|(?:这张|这个)(?:图|效果|风格|一样)")

# “再来一张”和“上一张”都不能区分谁发的图；这里只认用户亲自写出的归属。
BOT_IMAGE = re.compile(
    r"(?:你|机器人|bot)(?:自己)?(?:刚才|刚刚|之前|上次|刚|先前)?"
    r"(?:给我)?(?:画|发|生成|出|做|拍|传)(?:给我)?(?:出来|出|来|过|好|了)?的"
    r"|(?:你|机器人|bot)的(?:那张|这张|成图|作品)|(?:用|按|照|改)(?:刚才的|那张)?成图", re.I)
CONFLICT = re.compile(r"(?:别|不要|不用|不是|而非)[^，。；！？]{0,8}(?:你|机器人|bot|成图)"
                      r"|还是|或者|或是|原图|我发的|我传的", re.I)


@dataclass(frozen=True)
class Candidate:
    kind: str
    message: str
    index: int
    image: object


def user_words(event):
    """只取用户亲自发的文字，不把引用正文当作选图指令。"""
    parts = [p.text for source in event.get_extra("_livinghello_fragment_sources", ()) or (event,)
             for p in getattr(source, "get_messages", lambda: ())()
             if type(p).__name__ == "Plain" and isinstance(getattr(p, "text", None), str)]
    return "\n".join(parts).strip()


def waiting_prompt(event, draft):
    original = user_words(event)
    return draft + "\n用户原要求：" + original if original and original not in draft else draft


def candidates(event):
    result = []
    seen = set()
    for source in event.get_extra("_livinghello_fragment_sources", ()) or (event,):
        mid = str(getattr(getattr(source, "message_obj", None), "message_id", "") or "")
        direct = 0
        for part in getattr(source, "get_messages", lambda: ())():
            if type(part).__name__ == "Image":
                direct += 1
                group = [Candidate("direct", mid, direct, part)]
            elif type(part).__name__ == "Reply":
                quoted = str(getattr(part, "id", "") or "")
                images = (i for i in getattr(part, "chain", ()) or () if type(i).__name__ == "Image")
                group = [Candidate("quoted", quoted, n, i) for n, i in enumerate(images, 1)]
            else:
                continue
            for item in group:
                key = item.kind, item.message or id(item.image), item.index
                if key not in seen:
                    result.append(item)
                    seen.add(key)
    # 宿主没能带出引用链图片时，本插件按成图回执找回的那张才是真实可读的素材，
    # 此时引用链里剩下的只是读不出的文件名，不再作为候选。
    recovered = event.get_extra(RECOVERED)
    if recovered is not None:
        return [recovered]
    return result


def private_chat(event):
    return ":FriendMessage:" in str(getattr(event, "unified_msg_origin", ""))


def message_time(event):
    msg = getattr(event, "message_obj", None)
    raw = getattr(msg, "raw_message", None)
    stamp = raw.get("time") if isinstance(raw, dict) else getattr(raw, "time", None)
    stamp = stamp or getattr(msg, "timestamp", None)
    return stamp if type(stamp) in (int, float) and stamp > 0 else None


class Choices:
    def __init__(self):
        self.waiting = {}
        self.used = {}
        self.originals = {}
        self.recent = {}

    def key(self, event):
        origin = getattr(event, "unified_msg_origin", None)
        sender = getattr(event, "get_sender_id", lambda: None)()
        cid = event.get_extra(CID)
        return (str(origin), str(sender), str(cid)) if origin and sender and cid else None

    def prune(self):
        now = time.monotonic()
        for table in (self.waiting, self.used, self.originals, self.recent):
            for k in [k for k, v in table.items() if v[0] <= now]:
                del table[k]

    def pending(self, event):
        self.prune()
        return self.waiting.get(self.key(event))

    def note_original(self, event):
        self.prune()
        key = self.key(event)
        if key and any(c.kind == "direct" for c in candidates(event)):
            # 只留会话、发送者和到期时间，不缓存图片内容或地址。
            self.originals[key] = (time.monotonic() + TTL,)
        if not key or not private_chat(event):
            return
        for source in event.get_extra("_livinghello_fragment_sources", ()) or (event,):
            stamp = message_time(source)
            items = [c for c in candidates(source) if c.kind == "direct" and c.message]
            if not stamp or not items or source.get_sender_id() != event.get_sender_id():
                continue
            records = dict(self.recent.get(key, (0, {}))[1])
            for item in items:
                records[(item.message, item.index)] = (stamp, item)
            newest = max(t for t, _ in records.values())
            self.recent[key] = (time.monotonic() + TTL, {
                k: v for k, v in records.items() if newest-v[0] <= RECENT_ORIGINAL_SECONDS})

    def recent_at_message(self, event):
        end = message_time(event)
        if not end or not private_chat(event) or candidates(event):
            return []
        return [(start, item) for start, item in self.recent.get(self.key(event), (0, {}))[1].values()
                if 0 <= end-start <= RECENT_ORIGINAL_SECONDS]

    def bare_original(self, event):
        parts = candidates(event)
        return (private_chat(event) and bool(parts) and all(c.kind == "direct" for c in parts)
                and not user_words(event) and not self.pending(event))

    def clarify_previous(self, event, target, subject):
        current = candidates(event)
        quoted = {c.message for c in current if c.kind == "quoted"}
        if (len(current) == 1 and quoted and
                str(target.get("platform_message_id") or "") in quoted):
            return None
        key = self.key(event)
        self.prune()
        if key not in self.originals and not current and not event.get_extra("_livinghello_private_original"):
            return None
        raw = user_words(event) or str(getattr(event, "message_str", "") or "").strip()
        if not current and BOT_IMAGE.search(raw) and not CONFLICT.search(raw):
            return None
        self.unreadable(event, raw, subject)
        return ("未生图。用户原图和你发的成图都有可能。结合当前对话请用户引用想用的那张；"
                "已保留用户原要求，收到引用后再继续。")

    def unreadable(self, event, prompt, subject):
        # 只继承画面要求；不要保存已失效的附件或覆盖稍后到达的新请求。
        key = self.key(event)
        mid = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        if key and mid and not self.pending(event):
            self.waiting[key] = (time.monotonic()+RECENT_ORIGINAL_SECONDS, mid, prompt, subject, [])

    def resolve(self, event, args):
        mode = args.get("material_choice")
        key = self.key(event)
        old = self.pending(event)
        mid = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        stamp = (key, mid)
        if key and mid and stamp in self.used:
            return "这条选择已处理，不要重复生图。"
        if mode == "cancel":
            self.waiting.pop(key, None)
            return "已结束等待，本次不生图。"
        if mode == "resume" and not old:
            return "没有此用户在当前会话待补的生图请求；不要用其他人的要求或自动生图。"
        if old and mid == old[1]:
            return "本轮已经等待用户引用；不要换参数再次生图。"
        # 用户真的补了引用，只说“这张”时，附件比模型沿用的 previous 更可靠。
        pointing = user_words(event)
        # 模型明确指定本次需要用户素材时也能使用唯一的近期原图。
        needs_original = mode == "choose" or (mode is None and args.get("use_reference"))
        implicit = (private_chat(event) and not old and not candidates(event)
                    and (needs_original or POINTS_BACK.search(pointing)) and not BOT_IMAGE.search(pointing))
        if implicit and mode in ("choose", "previous", "ask", None) and args.get("material_source") != "quoted":
            recent = event.get_extra(RECENT) or []
            if len(recent) == 1 and args.get("material_number") is None:
                event.set_extra(SELECTED, recent[0])
                args.update(use_reference=True, require_previous_image=False)
                return None
            mode = "ask"
        short_selection = re.fullmatch(
            r"(?:就|是|用|选|照|按)*(?:这张|这个|这一张|我引用的)(?:图|图片)?[。！!\s]*", pointing)
        if (mode in (None, "choose", "previous") and (short_selection or (old and not pointing))
                and candidates(event)):
            mode = "resume" if old else "choose"
            args.pop("require_previous_image", None)
        if old and mode is None:
            return "先判断这是补选、取消还是独立新请求，不能跳过待确认素材。"
        if mode == "new" and args.get("subject") == "previous":
            return "独立新画需要确定主体；若明确改已发成图，请选择 previous。"
        if mode == "new":
            self.waiting.pop(key, None)
            args["use_reference"] = False
            return None
        if mode == "previous":
            self.waiting.pop(key, None)
            args.update(require_previous_image=True, use_reference=False, subject="previous")
            return None
        if mode not in (None, "choose", "ask", "resume"):
            return "素材选择无效，本次不生图。"
        if mode is None and not args.get("use_reference") and candidates(event):
            return "本次消息有素材，先明确选择新画、使用素材或询问；本次未生图。"
        if mode is None and not args.get("use_reference"):
            return None  # 兼容没有新参数的旧工具调用。
        current = candidates(event)
        items = current
        origin = args.get("material_source", "any")
        number = args.get("material_number")
        # 新引用若失效，也应清除旧候选，防止下一条序号误选旧图。
        has_material = any(type(c).__name__ not in ("Plain", "At") for source in
                           event.get_extra("_livinghello_fragment_sources", ()) or (event,)
                           for c in getattr(source, "get_messages", lambda: ())())
        if mode == "resume" and not items and number is not None and not has_material:
            items = old[4]
        choices = [v for v in items if origin in ("any", v.kind)]
        if not choices and origin != "any" and len(items) == 1:
            # 模型偶尔把“随消息直接带的图”标成 quoted 或反过来；本轮素材唯一时不因来源标签挡住。
            choices = list(items)
        if number is not None:
            choices = [v for v in choices if type(number) is int and v.index == number]
        prompt = old[2] if mode == "resume" else args.get("prompt", "")
        if mode == "resume":
            # 补引用时主模型若给了本轮完整画面描述（比待定时保留的原要求更具体），
            # 采用本次描述，避免完整的画面要求被用户原话覆盖。
            fresh = str(args.get("prompt") or "").strip()
            if len(fresh) >= 20 and len(fresh) > len(str(old[2] or "").strip()):
                prompt = fresh
        change = args.get("material_update") if mode == "resume" else None
        if change and isinstance(change, str) and not prompt.endswith("：" + change):
            prompt += "\n用户本次明确更新（冲突处以本次为准）：" + change
        if mode == "ask" or len(choices) != 1:
            if key and mid and (not old or mode != "resume"):
                self.waiting[key] = (time.monotonic()+RECENT_ORIGINAL_SECONDS, mid, waiting_prompt(event, prompt),
                                     args.get("subject"), current)
            elif old:
                self.waiting[key] = (old[0], old[1], prompt, old[3], current if has_material else old[4])
            return ("未生图。结合用户原话，只请对方引用或单发目标素材；一条里有多张请指序号。"
                    "如用户明确要组合多张，说明只支持一张底图，请其选主图，未经同意不把其他图改作文字。")
        if mode == "resume":
            args.update(prompt=prompt, subject=old[3])
            if key:
                self.used[(key,old[1])] = (time.monotonic()+TTL,)
        self.waiting.pop(key, None)
        event.set_extra(SELECTED, choices[0])
        args["use_reference"] = True
        if mode == "resume" and key and mid:
            self.used[stamp] = (time.monotonic()+TTL,)
        return None
