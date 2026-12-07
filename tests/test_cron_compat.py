"""AstrBot 4.29/4.30 cron 事件兼容：统一标记与回复健康识别。"""
from types import SimpleNamespace
import unittest

from event_compat import ensure_cron_marker, is_cron_event
from main import Main
from reply.guard_reply_health import is_cron_event as health_is_cron_event

PROMPT = (
    "<system_reminder>\n# CRON JOB CONTEXT\n"
    "The following object describes the scheduled task that triggered you:\n"
    '{"id": "cron-job-1", "name": "早八", "run_once": true, '
    '"note": "早安并拍一张自拍", "type": "active_agent"}\n'
    "You are now responding to a scheduled task.\n</system_reminder>"
)


class Event:
    def __init__(self, text="", platform="aiocqhttp", **extras):
        self.message_str = text
        self.extra = dict(extras)
        self.message_obj = SimpleNamespace(message_id="message-one")
        self.platform = platform

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_platform_name(self):
        return self.platform


class CronMessageEvent(Event):
    def __init__(self, **kwargs):
        super().__init__(platform="cron", **kwargs)


class AgentWakeupEvent(Event):
    def __init__(self, prompt=PROMPT, source="cron", source_id="cron-job-1", **kwargs):
        super().__init__(text=prompt, **kwargs)
        self.source = source
        self.source_id = source_id


class CronCompatTests(unittest.TestCase):
    def test_legacy_cron_extra_is_preserved(self):
        marker = {"id": "legacy-job", "run_once": False, "name": "旧任务"}
        event = CronMessageEvent(text="旧任务提醒", cron_job=marker)

        self.assertIs(ensure_cron_marker(event), marker)
        self.assertEqual(event.get_extra("cron_job"), marker)
        self.assertTrue(is_cron_event(event))
        self.assertTrue(health_is_cron_event(event))

    def test_agent_wakeup_cron_builds_full_marker(self):
        event = AgentWakeupEvent()

        self.assertTrue(ensure_cron_marker(event))
        self.assertEqual(event.get_extra("cron_job"), {
            "id": "cron-job-1", "run_once": True,
            "name": "早八", "note": "早安并拍一张自拍",
        })
        self.assertTrue(is_cron_event(event))
        self.assertTrue(health_is_cron_event(event))
        # 重复调用不能覆盖首次补出的标记。
        first = event.get_extra("cron_job")
        ensure_cron_marker(event)
        self.assertIs(event.get_extra("cron_job"), first)

    def test_agent_wakeup_without_optional_fields_does_not_fabricate(self):
        event = AgentWakeupEvent(prompt=(
            "# CRON JOB CONTEXT\n"
            '{"id": "cron-job-2", "run_once": false}\n'
        ))

        ensure_cron_marker(event)
        self.assertEqual(event.get_extra("cron_job"),
                         {"id": "cron-job-2", "run_once": False})

    def test_normal_message_and_non_cron_wakeup_are_untouched(self):
        normal = Event(text="普通聊天")
        plugin_wakeup = AgentWakeupEvent(source="plugin")

        for event in (normal, plugin_wakeup):
            with self.subTest(event=type(event).__name__):
                self.assertIsNone(ensure_cron_marker(event))
                self.assertIsNone(event.get_extra("cron_job"))
                self.assertFalse(is_cron_event(event))
                self.assertFalse(health_is_cron_event(event))


class CronHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_early_handler_marks_430_and_keeps_429_unchanged(self):
        guard = Main.__new__(Main)
        wakeup = AgentWakeupEvent()
        wakeup.message_obj.raw_message = {}
        await guard.mark_cron_wakeup(wakeup)
        self.assertEqual(wakeup.get_extra("cron_job"), {
            "id": "cron-job-1", "run_once": True,
            "name": "早八", "note": "早安并拍一张自拍",
        })

        legacy_marker = {"id": "legacy-job", "run_once": False, "name": "旧任务"}
        legacy = CronMessageEvent(text="旧任务提醒", cron_job=legacy_marker)
        legacy.message_obj.raw_message = {}
        await guard.mark_cron_wakeup(legacy)
        self.assertIs(legacy.get_extra("cron_job"), legacy_marker)

        normal = Event(text="普通聊天")
        normal.message_obj.raw_message = {"post_type": "message"}
        await guard.mark_cron_wakeup(normal)
        self.assertIsNone(normal.get_extra("cron_job"))


if __name__ == "__main__":
    unittest.main()
