import tempfile
import unittest

from reply.guard_reply_health import ReminderStore
from reply.guard_content_validation import (
    claim_violations,
    classify_tool,
    fallback_prompt,
    quote_violations,
    validate,
)


class ContentValidationTest(unittest.TestCase):
    def test_quote_must_match_supplied_source(self):
        self.assertEqual(quote_violations("你说「想你呢」", ["我有点想你呢"]), [])
        self.assertIn("quote_not_in_source",
                      quote_violations("你说「完全没说过」", ["我有点想你呢"]))

    def test_attribution_without_quote_is_flagged(self):
        self.assertIn("quote_missing", quote_violations("你说 想你呢", ["想你呢"]))

    def test_query_claim_needs_success_receipt(self):
        self.assertIn("receipt_missing", claim_violations("我查完了", []))
        self.assertEqual(claim_violations(
            "我查完了", [{"category": "query", "status": "success"}]), [])

    def test_send_claim_needs_sent_status(self):
        self.assertIn("sent_without_receipt",
                      claim_violations("图片发你了", [], "generated"))
        self.assertEqual(claim_violations("图片发你了", [], "sent"), [])

    def test_generate_claim_accepts_generated_but_not_prepared(self):
        self.assertEqual(claim_violations("画好了", [], "generated"), [])
        self.assertIn("generate_without_receipt",
                      claim_violations("画好了", [], "prepared"))

    def test_negation_and_question_are_not_completion_claims(self):
        self.assertEqual(claim_violations("还没做完，先等一下", []), [])
        self.assertEqual(claim_violations("查完了吗？", []), [])

    def test_tool_categories(self):
        self.assertEqual(classify_tool("send_message_to_user"), "send")
        self.assertEqual(classify_tool("web_search"), "query")
        self.assertEqual(classify_tool("livinghello_generate_image"), "generate")
        self.assertEqual(classify_tool("future_task"), "action")

    def test_fallback_prompt_has_no_fixed_output_sentence(self):
        prompt = fallback_prompt(["receipt_missing"])
        self.assertNotIn("还没确认好，先不瞎说", prompt)
        self.assertIn("不要编造完成", prompt)

    def test_fenced_and_inline_code_are_not_quotes_or_claims(self):
        text = '口头禅。\n```python\nif True:\n    print("ok")\n```\n`发送了`'
        self.assertEqual(quote_violations(text, []), [])
        self.assertEqual(claim_violations(text, []), [])

    def test_combo_validation(self):
        self.assertEqual(validate("好的", ["原话"], []), [])
        self.assertTrue(validate("你说「另一句」", ["原话"], []))

    def test_alert_throttle_is_separated_by_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ReminderStore(directory)
            self.assertTrue(store.claim_kind(1000, 600, "outage"))
            self.assertTrue(store.claim_kind(1001, 600, "content_validation"))
            self.assertFalse(store.claim_kind(1002, 600, "outage"))
            self.assertFalse(store.claim_kind(1003, 600, "content_validation"))


if __name__ == "__main__":
    unittest.main()
