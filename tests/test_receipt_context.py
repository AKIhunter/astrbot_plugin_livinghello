"""当前轮工具回执：最小字段、限量、去重。"""
import unittest

from reply.guard_receipt_context import compact_receipts, render_receipt_context


class ReceiptContextTest(unittest.TestCase):
    def test_only_minimal_fields_and_recent_items(self):
        raw = [
            {"tool": "old", "status": "success", "receipt_id": "r0", "summary": "旧", "at": 1},
            {"tool": "query", "status": "success", "receipt_id": "r1", "summary": "查到 3 条",
             "category": "query", "at": 2, "raw": "不应进入上下文"},
            {"tool": "image", "status": "failed", "receipt_id": "r2", "summary": "失败",
             "category": "generate", "at": 3},
        ]
        receipts = compact_receipts(raw, max_items=2)
        self.assertEqual([item.receipt_id for item in receipts], ["r1", "r2"])
        line = render_receipt_context(raw, max_items=2)
        self.assertIn('"id":"r1"', line)
        self.assertIn('"status":"failed"', line)
        self.assertNotIn("不应进入上下文", line)
        self.assertNotIn("schema", line)
        self.assertNotIn("工具说明", line)

    def test_no_receipts_returns_empty(self):
        self.assertEqual(render_receipt_context([]), "")


if __name__ == "__main__":
    unittest.main()
