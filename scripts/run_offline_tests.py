"""无AstrBot安装时用最小框架替身执行真实插件逻辑；不会接触部署或平台。"""
import enum
import importlib.util
import logging
import os
from pathlib import Path
import sys
import types
import unittest


def install_framework_stubs():
    def mod(name):
        result = types.ModuleType(name)
        result.__path__ = []
        sys.modules[name] = result
        return result

    mod("astrbot")
    api = mod("astrbot.api")
    api.logger = logging.getLogger("at-guard-offline")
    events = mod("astrbot.api.event")
    events.AstrMessageEvent = object

    class ResultContentType(enum.Enum):
        STREAMING_FINISH = enum.auto()

    events.ResultContentType = ResultContentType

    class MessageChain:
        def __init__(self):
            self.chain = []
        def message(self, text):
            self.chain.append(types.SimpleNamespace(text=text))
            return self
    events.MessageChain = MessageChain

    class Filters:
        EventMessageType = types.SimpleNamespace(ALL="all", GROUP_MESSAGE="group")
        def __getattr__(self, _):
            return lambda *args, **kwargs: lambda function: function
    events.filter = Filters()
    star = mod("astrbot.api.star")
    star.Context = star.Star = object
    star.StarTools = types.SimpleNamespace(get_data_dir=lambda *_: None)
    provider = mod("astrbot.api.provider")
    # 错误收尾会构造 LLMResponse；替身也须接受宿主的字段。
    provider.LLMResponse = types.SimpleNamespace
    provider.ProviderRequest = object
    components = mod("astrbot.api.message_components")

    class Plain:
        def __init__(self, text=""):
            self.text = text
    class At:
        def __init__(self, qq="", name=""):
            self.qq, self.name = qq, name
    class Image:
        def __init__(self, url="", file="", path=""):
            self.url, self.file, self.path = url, file, path
        @classmethod
        def fromURL(cls, url):
            return cls(url=url, file=url)
        @classmethod
        def fromFileSystem(cls, path):
            return cls(file=path, path=path)
    class Record(Image):
        def __init__(self, url="", file="", path="", text=""):
            super().__init__(url=url, file=file, path=path)
            self.text = text
    class Reply:
        def __init__(self, id="", sender_id="", sender_nickname="", message_str="",
                     text="", chain=None, time=0, **kwargs):
            self.id, self.sender_id, self.sender_nickname = id, sender_id, sender_nickname
            self.message_str, self.text, self.chain, self.time = message_str, text, chain or [], time
    components.Plain, components.At, components.Image, components.Reply = Plain, At, Image, Reply
    components.Record = Record
    core = mod("astrbot.core")
    core.logger = api.logger
    mod("astrbot.core.agent")
    message = mod("astrbot.core.agent.message")
    class TextPart:
        type = "text"
        def __init__(self, text=""):
            self.text = text
        def mark_as_temp(self):
            self.no_save = True
            return self
        def model_dump_for_context(self):
            data = {"type": self.type, "text": self.text}
            if getattr(self, "no_save", False):
                data["_no_save"] = True
            return data
    class ImageURLPart(TextPart):
        type = "image_url"
        class ImageURL:
            def __init__(self, url):
                self.url = url
        def __init__(self, image_url):
            self.image_url = image_url
        def model_dump_for_context(self):
            return {"type": self.type, "image_url": {"url": self.image_url.url},
                    "_no_save": getattr(self, "no_save", False)}
    message.TextPart, message.ImageURLPart = TextPart, ImageURLPart
    mod("astrbot.core.platform")
    message_type = mod("astrbot.core.platform.message_type")
    class MessageType(enum.Enum):
        GROUP_MESSAGE = "group"
        FRIEND_MESSAGE = "friend"
    message_type.MessageType = MessageType
    if os.environ.get("ASTRBOT_NATIVE_SOURCE"):
        # 显式提供快照时验证真实工具契约，仍不初始化宿主或平台。
        tests_dir = str(Path(__file__).resolve().parents[1] / "tests")
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        from host_fixtures import install_tools
        install_tools()
    web = mod("astrbot.api.web")
    web.request = types.SimpleNamespace()
    web.json_response = lambda data: data
    # 宿主错误响应保留 status/message；路由用例不能收到裸字符串。
    web.error_response = lambda message, status_code=400, **_: {
        "status": "error", "message": message, "status_code": status_code,
    }


def main():
    sys.dont_write_bytecode = True
    if importlib.util.find_spec("astrbot") is None:
        install_framework_stubs()
    # 脚本位于 scripts/，插件根与 tests/ 仍按原有方式加入导入路径。
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(root / "tests"))
    # 装了真实宿主时，把 4.29 的接口适配成测试书写时的契约（与 pytest 入口一致）。
    from host_contract import install
    install()
    suite = unittest.defaultTestLoader.discover(str(root / "tests"), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
