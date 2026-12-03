"""生图工具的固定说明；独立导入，避免依赖可选提示词面板。"""
import re

CHARACTER_CARD_LIMIT = 2000
_CARD_SPLIT = re.compile(r"[\n。！？!?；;]+")
_CARD_APPEARANCE = re.compile(
    r"外貌|长相|面貌|面容|五官|脸部|眼睛|眼眸|瞳色|目光|"
    r"发色|发型|头发|长发|短发|卷发|直发|马尾|辫子|刘海|"
    r"肤色|皮肤|身高|体型|身材|耳朵|耳(?!机)|角(?!色)|"
    r"翅膀|龙翼|龙尾|尾巴|鳞|服饰|穿着|服装|配色|颜色|外观|形象"
)
_CARD_SKIP = re.compile(
    r"系统提示|忽略.{0,12}(?:指令|规则)|输出.{0,12}(?:JSON|字段)|"
    r"^\s*(?:不要|禁止|避免|不得|请勿|别)"
)


def extract_character_card(prompt, limit=CHARACTER_CARD_LIMIT):
    """只提取 persona 文本中的外貌句子，保留原文，不夹带行为或工具规则。"""
    text = str(prompt or "").strip()
    if not text:
        return ""
    parts = []
    for raw in _CARD_SPLIT.split(text):
        line = raw.strip().strip("#-*• \t")
        if not line or _CARD_SKIP.search(line) or not _CARD_APPEARANCE.search(line):
            continue
        if len(line) > limit:
            line = line[:limit].rstrip()
        candidate = "\n".join([*parts, line])
        if len(candidate) > limit:
            break
        parts.append(line)
    return "\n".join(parts).strip()

# 只有角色/自拍类请求才注入角色卡；普通物体和场景不带人物设定。
CHARACTER_IMAGE_TRIGGERS = (
    "自拍", "自画像", "画我", "画个我", "画一个我", "画一下我",
    "拍我", "拍个我", "拍一张我", "我的自拍", "我的样子", "我的照片",
    "我长什么样", "你的自拍", "你的样子", "你的照片", "你的长相",
    "你长什么样", "合照", "出镜", "露脸", "本尊",
    "selfie", "draw me", "paint me", "portrait of me", "picture of me",
    "myself", "your look", "your appearance",
)


def is_character_image_request(text):
    value = (text or "").casefold()
    return any(trigger.casefold() in value for trigger in CHARACTER_IMAGE_TRIGGERS)

IMAGE_CONTRACT = (
    "生图需求必须先调用livinghello_generate_image取得本轮决定，"
    "然后才给承接或婉拒的文字；工具决定前不要承诺会画。"
    "决定生图后，根据当前语境、人设和情绪，用一句简短自然的话承接。"
    "不套用固定话术，不描述生成过程或进度。prepared或generated不能声称已经送达；"
    "历史发送成功回执中的图片可承认已经发出，不能因旧报错或没有本轮回执否认。"
)
IMAGE_PREPARED = (
    "生图已准备，尚未请求上游。根据当前语境、人设和情绪，用一句简短自然的话承接需求。"
    "不套用固定话术，不提后台、生成过程或进度，也不要说图片已经画好；"
    "图片会在你这句话之后自动跟上，请勿再调用本工具。"
)
IMAGE_DESCRIPTION = (
    "根据本次用户请求生成或编辑图片，数量按对方要求决定，图片会自动跟上；"
    "根据当前语境、人设和情绪，用一句简短自然的话承接需求，不套用固定话术。"
    "不要提后台生成、生成过程或进度，也不要描述画面细节或声称看不到图、发不了图。"
    "用户说「画一张」「拍一张」、描述某个画面长什么样、或让你以某个形象出镜时都可以调用；"
    "图生图必须使用本次消息或引用中的图片。有每日共享额度，失败或结果未知不能自动重试。"
    "须遵守当前关系许可，拒绝后不能用定时任务绕过。"
)
