"""QQ 原生表情：目录优先、内置兜底、未知 id 保留编号，群聊行为不变。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from face_catalog import BUILTIN_FACE_NAMES, format_face, load_face_names
from test_gate import gate_config, plugin
from test_reply_delivery import Event


class Face:
    """替身：宿主 Face 组件只有 id，类名就是 Face。"""

    def __init__(self, face_id):
        self.id = face_id


class Mface:
    """替身：部分适配器会把 mface 也放进消息链。"""

    def __init__(self, face_id=""):
        self.id = face_id


class QQEvent(Event):
    """名单校验需要真实平台名，否则会先命中 source_unknown。"""

    def get_platform_name(self):
        return "aiocqhttp"


class FacePlaceholderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        load_face_names(None)

    def tearDown(self):
        load_face_names(None)

    def test_builtin_table_covers_key_faces_and_unknown_keeps_id(self):
        self.assertEqual(len(BUILTIN_FACE_NAMES), 294)
        for face_id, name in (("1", "撇嘴"), ("14", "微笑"), ("182", "笑哭"), ("66", "爱心")):
            self.assertEqual(format_face(face_id), f"[表情:{name}]")
        self.assertEqual(format_face(489), "[表情:489]")
        self.assertEqual(format_face(None), "[表情]")

    def test_catalog_overrides_builtin_and_missing_ids_stay_readable(self):
        with tempfile.TemporaryDirectory() as folder:
            data_root = Path(folder)
            plugin_data = data_root / "plugin_data" / "astrbot_plugin_LivingHello"
            plugin_data.mkdir(parents=True)
            (data_root / "sys-face-catalog.json").write_text(json.dumps({
                "schemaVersion": 1,
                "packs": [{"packName": "测试", "emojis": [
                    {"qSid": "14", "qDes": "/微笑脸"},
                    {"qSid": "999", "qDes": "/测试表情"},
                    {"qSid": "😊", "qDes": "/emoji包跳过"},
                    {"qSid": "1000"},
                ]}],
            }), encoding="utf-8")

            names, source = load_face_names(plugin_data)

            self.assertTrue(source.endswith("sys-face-catalog.json"))
            self.assertEqual(format_face("14"), "[表情:微笑脸]")
            self.assertEqual(format_face("999"), "[表情:测试表情]")
            self.assertEqual(format_face("66"), "[表情:爱心]")
            self.assertEqual(format_face("489"), "[表情:489]")
            self.assertEqual(len(names), len(BUILTIN_FACE_NAMES) + 1)

    def test_broken_catalog_falls_back_to_builtin(self):
        with tempfile.TemporaryDirectory() as folder:
            plugin_data = Path(folder) / "plugin_data" / "astrbot_plugin_LivingHello"
            plugin_data.mkdir(parents=True)
            (plugin_data.parent.parent / "sys-face-catalog.json").write_text("{", encoding="utf-8")

            _, source = load_face_names(plugin_data)

            self.assertEqual(source, "builtin")
            self.assertEqual(format_face("14"), "[表情:微笑]")

    def test_pure_face_gets_named_placeholder_and_text_tokens_are_rewritten(self):
        guard = plugin(gate_config())

        face = Event()
        face.message_str = ""
        face.message_obj.message = [Face(14)]
        self.assertEqual(guard._fragment_text(face), "[表情:微笑]")
        self.assertEqual(guard._judged_snapshot(face)["text"], "[表情:微笑]")

        plain = Event()
        plain.message_str = "在吗[表情:66]"
        plain.message_obj.message = []
        self.assertEqual(guard._fragment_text(plain), "在吗[表情:爱心]")
        self.assertEqual(guard._judged_snapshot(plain)["text"], "在吗[表情:爱心]")

    def test_face_without_id_still_gets_plain_placeholder(self):
        guard = plugin(gate_config())
        event = Event()
        event.message_str = ""
        event.message_obj.message = [Mface()]
        self.assertEqual(guard._fragment_text(event), "[表情]")

    async def test_understanding_walk_uses_chinese_name(self):
        guard = plugin(gate_config(expression_takeover_enabled=True))
        event = Event()
        event.message_str = ""
        event.message_obj.message = [Face(182)]
        observation = await guard._understanding().parse(event)
        self.assertEqual(observation.text, "[表情:笑哭]")

    async def test_private_pure_face_writes_named_placeholder(self):
        guard = plugin(gate_config(expression_takeover_enabled=True))
        event = Event(group="")
        event.message_str = ""
        event.message_obj.message = [Face(14)]
        guard._understanding().parse = AsyncMock()
        await guard.parse_reply_input(event)
        self.assertEqual(event.message_str, "[表情:微笑]")

    async def test_group_pure_face_keeps_message_str_empty(self):
        guard = plugin(gate_config(expression_takeover_enabled=True))
        event = Event(group="1001")
        event.message_str = ""
        event.message_obj.message = [Face(14)]
        guard._record_incoming = Mock()
        guard._understanding().parse = AsyncMock()
        await guard.parse_reply_input(event)
        self.assertEqual(event.message_str, "")

    async def test_graylist_silence_still_wins_over_placeholder(self):
        guard = plugin(gate_config(message_graylist_groups=["1001"]))
        event = QQEvent()
        event.message_str = ""
        event.message_obj.message = [Face(1)]
        await guard.check_incoming_message_policy(event)
        await guard.stop_readonly_message_policy(event)
        self.assertTrue(event.stopped)
        self.assertEqual(event.get_extra("_livinghello_delivery_blocked"), "gray_silent")
        await guard.terminate()
