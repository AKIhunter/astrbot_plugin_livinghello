"""双插件真实门面时序验收：LH 生图工具 → LE 接口 → 待办库，逐步打印事实。

运行（仓库根 .workbuddy/tmp/release-1227 下）：
  python lh/tests/promise_followup_verbatim_e2e.py --trace

它不复述断言结论，而是把每一步落库后的状态原样打印出来：
  1) LH 侧生图失败（400 invalid_request_error → provider_error，尚未开始）
  2) LH 交接给 LE（handoff → accepted / waiting）
  3) 用户追问 "宝  拍给我的照片呢"，主模型调用工具只填 followup_id、不填 prompt
  4) LE 的 resume_image_followup 收到 prompt=None，按原画面走 verbatim
  5) 待办行变化：waiting → scheduled、retry_count 0 → 1、verbatim_restore=True
  6) 再追问一次：不会再次排期
"""
from pathlib import Path
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "tests", ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
import importlib.util
import run_offline_tests
if importlib.util.find_spec("astrbot") is None:
    # 只在这台机器没有可导入宿主时才用最小替身；有真实宿主时走真实 FunctionTool/Event。
    run_offline_tests.install_framework_stubs()
from host_contract import install as install_host_contract
install_host_contract()

import test_image_generation as fixtures
from images.guard_image_failure import http_failure

TRACE = "--trace" in sys.argv
if TRACE:
    sys.argv.remove("--trace")


def show(label, value):
    if TRACE:
        print("  [trace] %-24s %s" % (label, value), flush=True)


class FollowupVerbatimE2E(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp

    async def _handoff_waiting(self):
        """建一条与线上 14:06 同类的等待待办：provider_error、尚未开始、留存原画面。"""
        self.service.values["prompt_guard_retry_limit"] = 0
        root = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(root))
        from astrbot_plugin_livingemotion.tests.integration.test_application import application, Message
        from astrbot_plugin_livingemotion.contracts import Relationship
        app, host, _ = await application(Path(self.folder.name) / "emotion", {
            "relationship_image_refusal_close": 0,
        })
        event = Message("user-source", "请画窗边的猫")
        event.get_messages = lambda: []
        event.get_extra = lambda key, default=None: event.extra.get(key, default)
        event.chain_result = lambda chain: SimpleNamespace(chain=chain)
        event.send = AsyncMock()
        await app.on_message(event)
        app.current_relationship = AsyncMock(return_value=Relationship(score=500))
        # 夹具里的阶段婉拒是随机抽样；本用例只验证「交接→追问→原样恢复」链路，固定放行。
        app.request_action_policy = AsyncMock(return_value={
            "allowed": True, "reason": "relationship_allowed", "decision": "accept",
            "kind": "image", "strength": "normal", "stage": "stage_1", "refusal_percent": 0})
        app.promise_actions_active = lambda: True
        app._preparation_guard = AsyncMock(return_value=True)
        app.send_promise_notice = AsyncMock()
        self.plugin.config = {"coupling_livingemotion_enabled": True}
        self.plugin._livinghello_detached_enabled = True
        self.context.get_registered_star = lambda name: (
            SimpleNamespace(activated=True, star_cls=SimpleNamespace(api=app.api, application=app))
            if name == "astrbot_plugin_livingemotion" else None)
        return app, host, event

    async def test_followup_without_prompt_restores_through_real_facade(self):
        app, host, event = await self._handoff_waiting()
        try:
            # 步骤 1：LH 侧生图失败（400 请求无效 → provider_error，明确未开始）。
            self.service._request.side_effect = http_failure(
                400, '{"error":{"type":"invalid_request_error","code":"invalid_request_error"}}')
            job = dict(prompt="窗边的猫", use_reference=False, status="running")
            with patch("integrations.guard_livingemotion.API_TIMEOUT", 5.0):
                await self.service._run_image_job(event, job)
            pid = job["followup"]["promise_id"]
            row = await app._promises().promises.get(pid)
            show("1 交接后 待办", {"status": row["status"], "last_error": row["last_error"],
                                  "retry_count": row["retry_count"], "bucket": row["bucket"]})
            self.assertEqual((row["status"], row["last_error"]), ("waiting", "provider_error"))

            # 步骤 2：用户追问进度。主模型调用 LH 工具：只填 followup_id，不填 prompt。
            from astrbot_plugin_livingemotion.tests.integration.test_application import Message
            from images.guard_image_tool import GenerateImageTool
            tool = GenerateImageTool(service=self.service)
            ask = Message("ask-photo", "宝  拍给我的照片呢")
            ask.get_extra = lambda key, default=None: ask.extra.get(key, default)
            await app.on_message(ask)
            show("2 追问消息", {"id": "ask-photo", "text": "宝  拍给我的照片呢"})
            with patch("integrations.guard_livingemotion.API_TIMEOUT", 5.0):
                reply = await tool.call(ask, subject="livinghello",
                                        material_choice="existing", followup_id=pid)
            show("3 工具返回", reply)
            self.assertIn("恢复原待办", reply)

            # 步骤 3：LE 已把待办按原画面转排期，只允许一次。
            row = await app._promises().promises.get(pid)
            saved = json.loads(row["action_result_json"])
            show("4 恢复后 待办", {"status": row["status"], "retry_count": row["retry_count"],
                                  "bucket": row["bucket"], "prompt": saved.get("prompt"),
                                  "verbatim_restore": saved.get("verbatim_restore"),
                                  "reason": saved.get("reason")})
            self.assertEqual((row["status"], row["retry_count"]), ("scheduled", 1))
            self.assertTrue(saved["verbatim_restore"])
            self.assertEqual(saved["prompt"], "窗边的猫")
            self.assertEqual(saved["reason"], "用户追问进度，按原画面重拍")
            self.assertEqual(host.sends, 0)

            # 步骤 4：同一待办再追问不会重复排期。
            ask2 = Message("ask-photo-2", "拍的照片呢宝宝")
            ask2.get_extra = lambda key, default=None: ask2.extra.get(key, default)
            await app.on_message(ask2)
            with patch("integrations.guard_livingemotion.API_TIMEOUT", 5.0):
                reply2 = await tool.call(ask2, subject="livinghello",
                                         material_choice="existing", followup_id=pid)
            show("5 二次追问 工具返回", reply2)
            self.assertIn("原待办没有恢复", reply2)
            row = await app._promises().promises.get(pid)
            show("6 二次追问后 待办", {"status": row["status"], "retry_count": row["retry_count"]})
            self.assertEqual((row["status"], row["retry_count"]), ("scheduled", 1))
        finally:
            await app.terminate()


if __name__ == "__main__":
    unittest.main(verbosity=2)
