"""去重审计：昵称/QQ/群号/message_id 不重复，回执/工具说明不重复。"""
import unittest

from reply.guard_receipt_context import render_receipt_context
from reply.guard_structured_reply import derive_display_name


class DedupContextTest(unittest.TestCase):
    def test_identity_fields_are_not_injected_twice(self):
        # 消息流已有这些字段；display_name 只在渲染层派生，不再写进 prompt。
        stream = "User ID: 10001 Nickname: 测试用户 Group: 20001 message_id: m1"
        self.assertEqual(derive_display_name("", "", "测试用户", "10001"), "测试用户")
        receipt_line = render_receipt_context([
            {"tool": "query", "status": "success", "receipt_id": "r1",
             "summary": "查到 3 条", "at": 1},
        ])
        prompt = stream + "\n" + receipt_line
        self.assertEqual(prompt.count("10001"), 1)
        self.assertEqual(prompt.count("测试用户"), 1)
        self.assertEqual(prompt.count("20001"), 1)
        self.assertEqual(prompt.count("m1"), 1)
        self.assertEqual(prompt.count("receipts:"), 1)

    def test_receipt_line_has_no_schema_or_tool_help(self):
        line = render_receipt_context([
            {"tool": "ops_action", "status": "success", "receipt_id": "r1",
             "summary": "status ok", "at": 1},
        ])
        self.assertNotIn("parameters", line)
        self.assertNotIn("schema", line)
        self.assertNotIn("你可以调用工具", line)
        self.assertLess(len(line), 300)


if __name__ == "__main__":
    unittest.main()
