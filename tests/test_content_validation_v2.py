"""内容校验降级：引号只 shadow，回执类按 mode。"""
import unittest

from reply.guard_content_validation import (
    shadow_quote_violations,
    validate_for_mode,
)


class ContentValidationV2Test(unittest.TestCase):
    def test_quote_violation_is_shadow_only(self):
        text = "你说「完全没说过」"
        self.assertIn("quote_not_in_source", shadow_quote_violations(text, ["我有点想你呢"]))
        self.assertEqual(validate_for_mode(text, ["我有点想你呢"], [], mode="log"), [])
        self.assertEqual(validate_for_mode(text, ["我有点想你呢"], [], mode="enforce"), [])

    def test_claim_violation_is_reported_in_log_and_enforce(self):
        self.assertEqual(validate_for_mode("我查完了", [], [], mode="log"), ["receipt_missing"])
        self.assertEqual(validate_for_mode("我查完了", [], [], mode="enforce"), ["receipt_missing"])
        self.assertEqual(validate_for_mode("我查完了", [], [], mode="off"), [])

    def test_success_receipt_allows_completion_claim(self):
        receipts = [{"tool": "web_search", "category": "query", "status": "success"}]
        self.assertEqual(validate_for_mode("我查完了", [], receipts, mode="log"), [])
        self.assertEqual(validate_for_mode("我查完了", [], receipts, mode="enforce"), [])

    def test_negative_and_question_are_not_claims(self):
        self.assertEqual(validate_for_mode("还没查完", [], [], mode="log"), [])
        self.assertEqual(validate_for_mode("查完了吗？", [], [], mode="log"), [])

    def test_sent_and_generate_claims_still_need_status(self):
        self.assertEqual(validate_for_mode("图片发你了", [], [], "generated", "log"),
                         ["sent_without_receipt"])
        self.assertEqual(validate_for_mode("画好了", [], [], "prepared", "log"),
                         ["generate_without_receipt"])
        self.assertEqual(validate_for_mode("画好了", [], [], "generated", "log"), [])


if __name__ == "__main__":
    unittest.main()
