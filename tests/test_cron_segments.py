"""cron 纯文本按回复分段口径逐条发送；附件不拆，部分失败只补未发段。"""
import unittest
from types import SimpleNamespace

import mcp.types

from integrations.guard_tool_loop import GuardedToolExecutor
from reply.guard_native_reply import managed_regex
from reply.guard_segments import ReplySegments

TEXT = "第一段。第二段。第三段。"


class Event:
    unified_msg_origin = "offline:group:cron"

    def __init__(self, cron=True):
        self.extra = {"cron_job": {"id": "job-1"}} if cron else {}

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def is_stopped(self):
        return False


class Plugin:
    def __init__(self, *, split=True, managed=True):
        raw = dict(enable=split, only_llm_result=True, split_mode="regex",
                   regex=managed_regex(words_enabled=True) if managed else "(?s).+",
                   split_words=["。"], content_cleanup_rule="")
        self.config = {"expression_punct_cleanup": False}
        self.context = SimpleNamespace(
            get_config=lambda _: {"platform_settings": {"segmented_reply": raw}},
            get_registered_star=lambda _: None)
        self.segments = ReplySegments(self)


def outcome(text="Message sent to session test", *, error=False):
    return mcp.types.CallToolResult(
        content=[mcp.types.TextContent(type="text", text=text)], isError=error)


class Original:
    def __init__(self, fail_texts=()):
        self.calls = []
        self.fail_texts = set(fail_texts)

    async def execute(self, tool, run_context, **tool_args):
        self.calls.append(tool_args)
        text = ""
        messages = tool_args.get("messages") or []
        if messages and isinstance(messages[0], dict):
            text = str(messages[0].get("text", ""))
        if text in self.fail_texts:
            yield outcome("error: platform unavailable", error=True)
        else:
            yield outcome()


class CronSegmentTests(unittest.IsolatedAsyncioTestCase):
    def make(self, *, cron=True, plugin=None, fail_texts=()):
        event = Event(cron)
        context = SimpleNamespace(context=SimpleNamespace(event=event))
        original = Original(fail_texts)
        executor = GuardedToolExecutor(original, plugin or Plugin())
        tool = SimpleNamespace(name="send_message_to_user")
        return event, context, original, executor, tool

    async def collect(self, executor, tool, context, **args):
        return [item async for item in executor.execute(
            tool=tool, run_context=context, **args)]

    async def test_cron_plain_text_is_sent_by_segment(self):
        event, context, original, executor, tool = self.make()
        items = await self.collect(executor, tool, context, messages=[
            {"type": "plain", "text": TEXT}])
        self.assertEqual(len(original.calls), 3)
        self.assertEqual(
            [call["messages"][0]["text"] for call in original.calls],
            ["第一段。", "第二段。", "第三段。"])
        self.assertFalse(items[-1].model_dump(by_alias=True)["isError"])

    async def test_attachment_is_not_split(self):
        event, context, original, executor, tool = self.make()
        messages = [{"type": "plain", "text": TEXT},
                    {"type": "image", "url": "https://example.invalid/a.png"}]
        items = await self.collect(executor, tool, context, messages=messages)
        self.assertEqual(len(original.calls), 1)
        self.assertEqual(original.calls[0]["messages"], messages)
        self.assertEqual(len(items), 1)

    async def test_non_cron_message_is_not_split(self):
        event, context, original, executor, tool = self.make(cron=False)
        await self.collect(executor, tool, context, messages=[
            {"type": "plain", "text": TEXT}])
        self.assertEqual(len(original.calls), 1)

    async def test_split_disabled_is_not_reconstructed(self):
        event, context, original, executor, tool = self.make(
            plugin=Plugin(split=False))
        await self.collect(executor, tool, context, messages=[
            {"type": "plain", "text": TEXT}])
        self.assertEqual(len(original.calls), 1)

    async def test_host_managed_segments_are_untouched(self):
        event, context, original, executor, tool = self.make(
            plugin=Plugin(managed=False))
        await self.collect(executor, tool, context, messages=[
            {"type": "plain", "text": TEXT}])
        self.assertEqual(len(original.calls), 1)

    async def test_partial_failure_keeps_sent_and_retries_only_missing(self):
        event, context, original, executor, tool = self.make(
            fail_texts={"第二段。"})
        first = await self.collect(executor, tool, context, messages=[
            {"type": "plain", "text": TEXT}])
        self.assertTrue(first[-1].model_dump(by_alias=True)["isError"])
        self.assertEqual(len(original.calls), 3)
        # 重试同一轮只补未发的第二段；已发的一、三段不重发。
        original.fail_texts.clear()
        second = await self.collect(executor, tool, context, messages=[
            {"type": "plain", "text": TEXT}])
        self.assertEqual(len(original.calls), 4)
        self.assertEqual(original.calls[-1]["messages"][0]["text"], "第二段。")
        self.assertFalse(second[-1].model_dump(by_alias=True)["isError"])


if __name__ == "__main__":
    unittest.main()
