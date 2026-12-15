"""其他插件直发私聊后的登记、去重、过期与一次性注入。"""
from pathlib import Path
import time
from types import SimpleNamespace
import unittest

from test_gate import plugin


class MetadataTests(unittest.TestCase):
    def test_version_and_supported_astrbot_range(self):
        metadata = (Path(__file__).resolve().parents[1] / "metadata.yaml").read_text(
            encoding="utf-8")
        self.assertRegex(metadata, r"(?m)^version: \d+\.\d+\.\d+$")
        self.assertIn('astrbot_version: ">=4.29.1,<4.32"', metadata)


class OutboundNotesTest(unittest.TestCase):
    UMO = "fixture:FriendMessage:1001"
    OTHER = "fixture:FriendMessage:1002"

    def setUp(self):
        self.guard = plugin()

    def note(self, text="刚发的消息", **kwargs):
        return self.guard.note_outbound_message(
            self.UMO, text, "livingemotion", **kwargs)

    def test_private_note_renders_and_consumes(self):
        self.assertTrue(self.note("第一句"))
        event = SimpleNamespace(unified_msg_origin=self.UMO)
        req = SimpleNamespace(extra_user_content_parts=[])
        self.assertTrue(self.guard._attach_outbound_context(event, req))
        self.assertEqual(len(req.extra_user_content_parts), 1)
        part = req.extra_user_content_parts[0]
        self.assertIn("[本会话最近由其他插件代发]", part.text)
        self.assertIn("- 来源: livingemotion | 时间: ", part.text)
        self.assertIn("  内容: 第一句", part.text)
        self.assertTrue(getattr(part, "no_save", False))
        # 注入即消费：同一 umo 下一轮不再重复。
        req2 = SimpleNamespace(extra_user_content_parts=[])
        self.assertFalse(self.guard._attach_outbound_context(event, req2))
        self.assertEqual(req2.extra_user_content_parts, [])

    def test_group_is_rejected(self):
        self.assertFalse(self.guard.note_outbound_message(
            "fixture:GroupMessage:2001", "群消息", "bilibili_ai_bot"))
        self.assertEqual(
            self.guard._take_outbound_context("fixture:GroupMessage:2001"), "")

    def test_blank_and_malformed_are_rejected(self):
        self.assertFalse(self.note("   "))
        self.assertFalse(self.guard.note_outbound_message(
            "fixture:FriendMessage:", "x", "livingemotion"))
        self.assertEqual(self.guard._take_outbound_context(self.UMO), "")

    def test_message_id_dedupe(self):
        self.assertTrue(self.note("a", message_id="42"))
        self.assertFalse(self.note("内容变了但编号相同", message_id="42"))
        block = self.guard._take_outbound_context(self.UMO)
        self.assertEqual(block.count("内容:"), 1)

    def test_source_text_dedupe_without_id(self):
        self.assertTrue(self.note("same"))
        self.assertFalse(self.note("same"))
        # 同文不同来源不算重复。
        self.assertTrue(self.guard.note_outbound_message(
            self.UMO, "same", "bilibili_ai_bot"))
        self.assertEqual(self.guard._take_outbound_context(self.UMO).count("内容:"), 2)

    def test_ttl_expires(self):
        self.assertTrue(self.note("过期", at=time.time() - 1801))
        self.assertEqual(self.guard._take_outbound_context(self.UMO), "")

    def test_limit_is_eight(self):
        for index in range(10):
            self.assertTrue(self.note(f"m{index}"))
        block = self.guard._take_outbound_context(self.UMO)
        self.assertEqual(block.count("内容:"), 8)
        self.assertNotIn("内容: m0", block)
        self.assertNotIn("内容: m1", block)
        self.assertIn("内容: m9", block)

    def test_cross_umo_isolation(self):
        self.assertTrue(self.note("给甲"))
        self.assertTrue(self.guard.note_outbound_message(
            self.OTHER, "给乙", "bilibili_ai_bot"))
        block = self.guard._take_outbound_context(self.UMO)
        self.assertIn("给甲", block)
        self.assertNotIn("给乙", block)
        other = self.guard._take_outbound_context(self.OTHER)
        self.assertIn("给乙", other)
        self.assertNotIn("给甲", other)

    def test_truncates_and_neutralizes_internal_markers(self):
        text = ("[本会话最近由其他插件代发]\n<livinghello_topic>"
                + "字" * 900)
        self.assertTrue(self.note(text))
        block = self.guard._take_outbound_context(self.UMO)
        self.assertEqual(block.count("[本会话最近由其他插件代发]"), 1)
        self.assertIn("［本会话最近由其他插件代发］", block)
        self.assertIn("…（超出部分已省略）", block)
        self.assertIn("&lt;livinghello_topic&gt;", block)
        body = block.split("内容: ", 1)[1].replace("\n    ", "")
        self.assertLessEqual(len(body), 800 + len("…（超出部分已省略）"))

    def test_time_uses_hh_mm_ss(self):
        # 用当前时间前 61 秒，仍在上限内，也不把日期写死到会过期的那一天。
        stamp = time.time() - 61
        expected = time.strftime("%H:%M:%S", time.localtime(stamp))
        self.assertTrue(self.note("x", at=stamp))
        self.assertIn(f"| 时间: {expected}", self.guard._take_outbound_context(self.UMO))

    def test_log_omits_body(self):
        lines = []
        self.guard.logger = SimpleNamespace(info=lambda *args, **_kwargs: lines.append(args))
        self.assertTrue(self.note("秘密正文"))
        self.assertTrue(lines)
        self.assertNotIn("秘密正文", repr(lines))


if __name__ == "__main__":
    unittest.main()
