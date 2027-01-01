"""14:06 事故回放：HTTP 200 + invalid_request_error 现在会走规则改写后重试，而不是一次就停。

运行（仓库根 .workbuddy/tmp/release-1227 下）：
  python lh/tests/provider_error_repair_e2e.py --trace

不请求真实上游：用假 _request 模拟「原句被上游判无效、改过的那句能过」，
逐步打印每次实际发出去的描述与最终结果。

  1) 首轮：14:06 的原始描述原样发出（不套规则）→ 上游 200 invalid_request_error
  2) 规则表（生产 leg_knee_apart）命中：双膝分开 → 一条腿自然屈起
  3) 第二次请求：改后描述 → 成功
  4) 对照：关闭提示词映射时同句不再重发，只请求 1 次就交出 provider_error
"""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "tests", ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
import importlib.util
import run_offline_tests
if importlib.util.find_spec("astrbot") is None:
    run_offline_tests.install_framework_stubs()
from host_contract import install as install_host_contract
install_host_contract()

import test_image_generation as fixtures
from images.guard_image_failure import http_failure

TRACE = "--trace" in sys.argv
if TRACE:
    sys.argv.remove("--trace")

# 14:06 待办（b650bdd8）实际发出去的首轮描述，原文照抄。
INCIDENT_PROMPT = (
    "一名成年女性主体跪坐在浅色地毯上，背景是垂挂的白色布幕。她本人右手持手机自拍："
    "右臂向右前上方伸直，手机位于右前上方、略高于眼睛，镜头以广角略俯拍朝向主体，距离约一臂，"
    "使人物从头顶到脚完整入镜；手机右侧边缘自然入画，不遮挡脸部和躯干。她双膝分开跪坐，"
    "臀部靠近脚跟但略抬，双膝朝向左右前方，左膝在前偏左、右膝在后偏右；左小腿向右后方折，"
    "左脚位于画面左下侧，右小腿向左后方折，右脚位于右后侧，双脚背贴地、轮廓前后错开，"
    "均被白色连裤丝袜完整包裹，脚踝处系黑色皮质束带。她穿黑色蕾丝吊带睡裙，细肩带、低胸贴身，"
    "裙摆堆叠在大腿根；左手弯曲抬起，拇指和食指捏住左胸侧裙襟向外轻拉，形成自然褶皱。"
    "她半眯眼看向镜头，嘴唇微张，嘴角带挑逗意味的微笑，脸颊微红。"
    "成图为竖幅全身自拍画面，人物居中略偏左，白布幕和浅色地毯完整可见。")

# 生产 image_prompt_rules.json 里命中的那一条（只读抄录）。
PRODUCTION_RULE = {
    "id": "leg_knee_apart", "type": "token", "from": "双膝分开", "to": "一条腿自然屈起",
    "requires_confirmation": True,
    "notice": "该写法实测易被拒，规则已给出验证过的替代写法，自动采用。",
}

REJECTED_BODY = json.dumps({"error": {
    "type": "invalid_request_error",
    "message": "无法生成该图片。请修改提示词后重试。"}})


def show(label, value):
    if TRACE:
        print("  [trace] %-22s %s" % (label, value), flush=True)


class ProviderErrorRepairE2E(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp

    def _install_rules(self):
        (self.plugin.data_dir / "image_prompt_rules.json").write_text(
            json.dumps({"version": 1, "rules": [PRODUCTION_RULE]}, ensure_ascii=False),
            encoding="utf-8")

    def _fake_upstream(self, calls):
        async def request(values, connection, prompt, reference):
            calls.append(prompt)
            if "双膝分开" in prompt:
                raise http_failure(200, REJECTED_BODY)
            return (self.output, "")
        return request

    async def test_incident_prompt_is_rewritten_then_generated(self):
        self._install_rules()
        self.service.values["prompt_guard_retry_limit"] = 5
        self.service.prompt_text = None         # 只验证规则表改写，不依赖改词模型
        calls = []
        self.service._request = self._fake_upstream(calls)
        event = fixtures.Event()
        await self.service.generate(event, INCIDENT_PROMPT)

        show("1 第1次请求是否原句", "双膝分开跪坐" in calls[0])
        self.assertIn("双膝分开跪坐", calls[0])
        show("2 总请求次数", len(calls))
        self.assertEqual(len(calls), 2)
        show("3 第2次请求改后句", "一条腿自然屈起" in calls[1])
        self.assertIn("一条腿自然屈起", calls[1])
        self.assertNotIn("双膝分开跪坐", calls[1])
        pending = event.get_extra("_livinghello_pending_image")
        show("4 最终结果", {"pending": bool(pending),
                           "failure": event.get_extra("_livinghello_image_failure")})
        self.assertIsNotNone(pending)
        self.assertIsNone(event.get_extra("_livinghello_image_failure"))
        show("5 改写计数", event.get_extra("_livinghello_prompt_retry_count"))
        self.assertEqual(event.get_extra("_livinghello_prompt_retry_count"), 1)

    async def test_without_mapping_the_same_prompt_is_not_resent(self):
        # 对照：映射关闭时规则表不生效，没有新说法就不该把同句再发一遍。
        self._install_rules()
        self.service.values["prompt_guard_enabled"] = False
        self.service.prompt_text = None
        calls = []
        self.service._request = self._fake_upstream(calls)
        event = fixtures.Event()
        await self.service.generate(event, INCIDENT_PROMPT)

        show("对照 总请求次数", len(calls))
        self.assertEqual(len(calls), 1)
        failure = event.get_extra("_livinghello_image_failure")
        show("对照 失败类型", (failure["kind"], failure["failure_class"]))
        self.assertEqual((failure["kind"], failure["failure_class"]),
                         ("provider_error", "provider_error"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
