"""真实 4.30 cron 生图桥接：先补 cron_job，再让 LE 回填 context。"""
import unittest
from types import SimpleNamespace

from event_compat import ensure_cron_marker
from integrations.guard_livingemotion import image_permission

ROUTE = "snowluma_onebot:FriendMessage:851911696"
PROMPT = (
    "<system_reminder>\n# CRON JOB CONTEXT\n"
    "The following object describes the scheduled task that triggered you:\n"
    '{"id": "cron-job-1", "name": "早八", "run_once": true, '
    '"note": "早安并拍一张自拍", "type": "active_agent"}\n'
    "</system_reminder>"
)
SCOPE = {
    "instance_id": "instance-1",
    "bot_id": "bot-1",
    "persona_id": "大小姐",
    "adapter_id": "snowluma_onebot",
    "platform": "qq",
    "scene_kind": "private",
    "scene_id": "851911696",
    "account_id": "851911696",
    "persona_revision": "persona-1",
    "identity_revision": "local:abc",
    "audience": ["qq:3820409847", "qq:851911696"],
    "route": ROUTE,
}


class AgentWakeupEvent:
    """只实现桥接真正会碰到的接口；类名用于 event_compat 的精确识别。"""

    def __init__(self):
        self.message_str = PROMPT
        self.source = "cron"
        self.source_id = "cron-job-1"
        self.unified_msg_origin = ROUTE
        self.extra = {}
        self.message_obj = SimpleNamespace(message_id="message-one")

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_sender_id(self):
        return "851911696"

    def get_group_id(self):
        return ""

    def get_platform_name(self):
        return "snowluma_onebot"


class LEAPI:
    def __init__(self):
        self.api_version = 1
        self.calls = []

    async def get_capabilities(self, context=None):
        return {
            "api_version": 1,
            "status": "ok",
            "mode": "active",
            "enabled": True,
            "instance_id": SCOPE["instance_id"],
            "operations": ["get_action_policy"],
        }

    async def get_action_policy(self, context, *, event):
        self.calls.append(context)
        if context is None:
            # 真实 LE 在 cron 预热时会从已登记会话重建并回填 context。
            event.set_extra("livingemotion:context", dict(SCOPE))
            return {"status": "ok", "api_version": 1, "data": {}}
        return {
            "status": "ok",
            "api_version": 1,
            "contract": "livingemotion.image-policy.v1",
            "data": {
                "allowed": True,
                "reason": "relationship_allowed",
                "decision": "accept",
                "kind": "image",
                "strength": "normal",
            },
        }


class LEClass:
    def __init__(self):
        self.api = LEAPI()
        self.application = SimpleNamespace(
            closed=False, config=SimpleNamespace(enabled=True))


class FakeContext:
    def __init__(self):
        self.star_cls = LEClass()

    def get_registered_star(self, name):
        if name == "astrbot_plugin_livingemotion":
            return SimpleNamespace(activated=True, star_cls=self.star_cls)
        return None


class CronImageBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = {"coupling_livingemotion_enabled": True}
        self.context = FakeContext()

    async def test_without_cron_marker_is_denied(self):
        event = AgentWakeupEvent()
        result = await image_permission(self.context, event, self.config)

        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "relationship_unavailable")
        self.assertEqual(self.context.star_cls.api.calls, [])
        self.assertIsNone(event.get_extra("livingemotion:context"))

    async def test_430_cron_marker_backfills_context_and_allows(self):
        event = AgentWakeupEvent()
        ensure_cron_marker(event)

        result = await image_permission(self.context, event, self.config)

        self.assertTrue(result["allowed"])
        self.assertEqual(result["reason"], "relationship_allowed")
        self.assertEqual(self.context.star_cls.api.calls[0], None)
        self.assertEqual(self.context.star_cls.api.calls[1], SCOPE)
        self.assertEqual(event.get_extra("livingemotion:context"), SCOPE)
        self.assertEqual(event.get_extra("cron_job")["id"], "cron-job-1")


if __name__ == "__main__":
    unittest.main()
