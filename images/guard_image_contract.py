"""生图工具的固定说明；独立导入，避免依赖可选提示词面板。"""

# 未提交主体的旧调用仍按原有关键词兼容。
IMAGE_SUBJECTS = ("livinghello", "previous", "other")
IMAGE_SUBJECT = "_livinghello_image_subject"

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
