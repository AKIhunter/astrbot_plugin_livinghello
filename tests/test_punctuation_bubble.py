"""气泡级标点保留：代码、链接、括号、场景动作、多段长文不参与标点清理。"""
import unittest
from types import SimpleNamespace

from astrbot.api.message_components import Plain

from console.guard_webui import _coerce, EDITABLE
from reply.guard_expression import (_DEFAULT_CHAT_PUNCT, Expression, normalize_punctuation,
                                    preserve_punctuation, punct_chars)
from reply.guard_native_reply import managed_regex
from reply.guard_segments import ReplySegments


class PunctuationBubbleTests(unittest.TestCase):
    def test_short_chat_still_gets_spaces(self):
        self.assertFalse(preserve_punctuation("普通，聊天。"))
        self.assertEqual(normalize_punctuation("普通，聊天。", space="1"), "普通 聊天")

    def test_code_link_and_bracket_bubbles_keep_punctuation(self):
        bt = chr(96)
        for text in (
            "看 " + bt + "pip install x" + bt + " 就行。",
            bt * 3 + "python\nprint(1)\n" + bt * 3,
            "看这个 https://example.com/a?b=1。",
            "（笑）",
        ):
            with self.subTest(text=text):
                self.assertTrue(preserve_punctuation(text))

    def test_scene_action_and_multiline_keep_punctuation(self):
        for text in ("*抬手挡住。* 别闹。", "第一段。\n\n第二段！", "很长的一段话。" * 20):
            with self.subTest(text=text):
                self.assertTrue(preserve_punctuation(text))

    def test_chinese_quotes_do_not_exempt_whole_bubble_but_brackets_still_do(self):
        for text in ("他说“好，走吧。”", "她问：‘明天还来吗？’",
                     "「重复。重复。」", "『已确认。』"):
            with self.subTest(text=text):
                self.assertFalse(preserve_punctuation(text))
        for text in ("（笑着说，别闹。）", "(see, this)", "【说明，备注。】",
                     "[note, here]", "《标题，副标题。》", "〈角度，标题。〉"):
            with self.subTest(text=text):
                self.assertTrue(preserve_punctuation(text))

    def test_quote_exemption_removed_but_other_skip_rules_remain(self):
        for text in ("看 “https://example.com/a，b。”",
                     "“第一段。\n第二段。”",
                     "“" + "很长的一段话。" * 20 + "”"):
            with self.subTest(text=text):
                self.assertTrue(preserve_punctuation(text))

    def test_quote_bubble_is_cleaned_while_parenthesized_bubble_is_preserved(self):
        native = {
            "enable": True,
            "only_llm_result": True,
            "split_mode": "regex",
            "regex": managed_regex(),
            "split_words": [],
            "content_cleanup_rule": "",
        }
        plugin = SimpleNamespace(
            config={
                "expression_takeover_enabled": True,
                "expression_punct_cleanup": True,
                "expression_punct_chars": "，。",
                "expression_punct_space": "1",
            },
            context=SimpleNamespace(get_config=lambda _: {
                "platform_settings": {"segmented_reply": native}}),
        )
        event = SimpleNamespace(unified_msg_origin="offline:test", get_extra=lambda *_: None)
        result = SimpleNamespace(
            chain=[Plain("他说“好，走吧。”后面还有一句。\n"
                         "「重复。重复。」\n"
                         "（笑着说，别闹。）")],
            is_llm_result=lambda: True,
        )
        self.assertTrue(ReplySegments(plugin).prepare(event, result))
        self.assertEqual([c.text for c in result.chain if isinstance(c, Plain)], [
            "他说“好 走吧 ”后面还有一句",
            "「重复 重复 」",
            "（笑着说，别闹。）",
        ])


class PunctuationCharsTests(unittest.TestCase):
    def test_default_set_expands_rare_punctuation_and_excludes_technical_ascii(self):
        for char in ("‥", "‼", "‽", "〃", "﹏", "＄", "％", "＊", "＼", "＿", "＠"):
            self.assertIn(char, _DEFAULT_CHAT_PUNCT)
        for char in "%&*/\\<>|+=^_@#$-":
            self.assertNotIn(char, _DEFAULT_CHAT_PUNCT)
        for char in _DEFAULT_CHAT_PUNCT:
            self.assertFalse(char.isalnum() or char.isspace() or ord(char) < 32)

    def test_empty_or_missing_config_uses_default_set(self):
        self.assertEqual(punct_chars({}), _DEFAULT_CHAT_PUNCT)
        self.assertEqual(punct_chars({"expression_punct_chars": ""}), _DEFAULT_CHAT_PUNCT)
        self.assertEqual(punct_chars({"expression_punct_chars": "   "}), _DEFAULT_CHAT_PUNCT)
        self.assertEqual(punct_chars({"expression_punct_chars": "，。"}), "，。")

    def test_custom_chars_only_clean_listed_characters(self):
        self.assertEqual(normalize_punctuation("甲，乙。丙！", chars="，。"), "甲 乙 丙！")
        self.assertEqual(normalize_punctuation("甲，乙。丙！", chars=""), "甲 乙 丙")

    def test_send_and_tool_paths_share_custom_chars(self):
        config = {
            "expression_takeover_enabled": True,
            "expression_punct_cleanup": True,
            "expression_punct_chars": "，",
            "expression_punct_space": "1",
        }
        expression = Expression(SimpleNamespace(config=config))
        chain = expression.punctuation_chain([Plain("甲，乙。丙！")])
        self.assertEqual([c.text for c in chain if isinstance(c, Plain)], ["甲 乙。丙！"])
        arguments = {"messages": [{"type": "plain", "text": "甲，乙。丙！"}]}
        expression.tool_arguments(SimpleNamespace(name="send_message_to_user"), arguments)
        self.assertEqual(arguments["messages"][0]["text"], "甲 乙。丙！")

    def test_segment_path_uses_custom_chars_after_splitting(self):
        native = {
            "enable": True,
            "only_llm_result": True,
            "split_mode": "regex",
            "regex": managed_regex(),
            "split_words": [],
            "content_cleanup_rule": "",
        }
        plugin = SimpleNamespace(
            config={
                "expression_takeover_enabled": True,
                "expression_punct_cleanup": True,
                "expression_punct_chars": "，",
                "expression_punct_space": "1",
            },
            context=SimpleNamespace(get_config=lambda _: {
                "platform_settings": {"segmented_reply": native}}),
        )
        event = SimpleNamespace(unified_msg_origin="offline:test", get_extra=lambda *_: None)
        result = SimpleNamespace(chain=[Plain("甲，乙。丙！")], is_llm_result=lambda: True)
        self.assertTrue(ReplySegments(plugin).prepare(event, result))
        self.assertEqual([c.text for c in result.chain if isinstance(c, Plain)], ["甲 乙。丙！"])

    def test_backend_validation_normalizes_and_rejects_invalid_chars(self):
        self.assertIn("expression_punct_chars", EDITABLE)
        self.assertEqual(_coerce("expression_punct_chars", ""), "")
        self.assertEqual(_coerce("expression_punct_chars", "，。，"), "，。")
        for value in ("， 。", "，\n。", "，\x00。", "abc", "123", "汉字", "，。" * 33):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _coerce("expression_punct_chars", value)


if __name__ == "__main__":
    unittest.main()
