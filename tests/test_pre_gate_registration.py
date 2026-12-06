"""回归：预 gate 只能是内部辅助方法，不能注册成 AstrBot 事件处理器。"""
import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _function(name):
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"main.py missing {name}")


class PreGateRegistrationTest(unittest.TestCase):
    def test_pre_gate_allow_is_not_registered_as_event_handler(self):
        # AstrBot 的 event_message_type 装饰器只向处理器传 event；
        # _pre_gate_allow 需要 snapshot/scope，注册后会报 missing arguments。
        node = _function("_pre_gate_allow")
        self.assertEqual(
            node.decorator_list, [],
            "_pre_gate_allow must stay an internal helper, not an event handler",
        )
        args = [arg.arg for arg in node.args.args]
        self.assertEqual(args[0], "self")
        self.assertIn("snapshot", args)
        self.assertIn("scope", args)

    def test_pre_gate_allow_is_called_with_snapshot_and_scope(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_pre_gate_allow"
        ]
        self.assertTrue(calls, "expected the internal _register_fragments call")
        self.assertTrue(all(len(call.args) == 3 for call in calls))


if __name__ == "__main__":
    unittest.main()
