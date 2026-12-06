"""结构化回复：称呼派生、ID 校验、Reply/At 渲染。"""
import unittest

from astrbot.api.message_components import At, Plain, Reply
from reply.guard_structured_reply import (
    allowed_ids_from_event,
    derive_display_name,
    parse_structured_reply,
    render_structured_reply,
)


class StructuredReplyTest(unittest.TestCase):
    def test_display_name_priority_is_single_value(self):
        self.assertEqual(derive_display_name("阿龙", "记忆名", "昵称", "10001"), "阿龙")
        self.assertEqual(derive_display_name("", "记忆名", "昵称", "10001"), "记忆名")
        self.assertEqual(derive_display_name("", "", "昵称", "10001"), "昵称")
        self.assertEqual(derive_display_name("", "", "", "10001"), "10001")
        self.assertEqual(derive_display_name("", "", "", ""), "你")

    def test_valid_structured_reply(self):
        parsed, error = parse_structured_reply(
            '{"reply_text":"收到","reply_to_message_id":"m1","mention_user_ids":["u2"]}',
            allowed_reply_ids={"m1"}, allowed_mention_ids={"u2"}, private=False,
        )
        self.assertEqual(error, "")
        self.assertTrue(parsed.structured)
        self.assertEqual(parsed.reply_text, "收到")
        self.assertEqual(parsed.reply_to_message_id, "m1")
        self.assertEqual(parsed.mention_user_ids, ("u2",))

    def test_invalid_ids_are_rejected(self):
        _, error = parse_structured_reply(
            '{"reply_text":"收到","reply_to_message_id":"missing"}',
            allowed_reply_ids={"m1"}, private=False,
        )
        self.assertEqual(error, "unknown_reply_to")
        _, error = parse_structured_reply(
            '{"reply_text":"收到","mention_user_ids":["stranger"]}',
            allowed_mention_ids={"u2"}, private=False,
        )
        self.assertEqual(error, "unknown_mention")

    def test_private_mention_is_rejected(self):
        _, error = parse_structured_reply(
            '{"reply_text":"收到","mention_user_ids":["u2"]}',
            allowed_mention_ids={"u2"}, private=True,
        )
        self.assertEqual(error, "mention_in_private")

    def test_plain_text_passes_without_structured(self):
        parsed, error = parse_structured_reply("普通回复", private=True)
        self.assertEqual(error, "")
        self.assertFalse(parsed.structured)
        self.assertEqual(parsed.reply_text, "普通回复")

    def test_render_builds_reply_at_and_text(self):
        parsed, _ = parse_structured_reply(
            '{"reply_text":"收到","reply_to_message_id":"m1","mention_user_ids":["u2"]}',
            allowed_reply_ids={"m1"}, allowed_mention_ids={"u2"}, private=False,
        )
        chain = render_structured_reply(parsed)
        self.assertIsInstance(chain[0], Reply)
        self.assertEqual(str(chain[0].id), "m1")
        self.assertIsInstance(chain[1], At)
        self.assertEqual(str(chain[1].qq), "u2")
        self.assertIsInstance(chain[2], Plain)
        self.assertEqual(chain[2].text, "收到")

    def test_allowed_ids_from_event_uses_existing_fields(self):
        class Component:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class Event:
            message_obj = Component(message_id="m1")

            def get_sender_id(self):
                return "u1"

            def get_self_id(self):
                return "bot"

            def get_messages(self):
                return [Component(id="m0"), Component(qq="u2")]

            def get_extra(self, key, default=None):
                return [{"message_id": "m2"}] if key == "_livinghello_fragments" else default

        reply_ids, mention_ids = allowed_ids_from_event(Event())
        self.assertEqual(reply_ids, {"m1", "u1", "m0", "m2"})
        self.assertEqual(mention_ids, {"u1", "bot", "u2"})


if __name__ == "__main__":
    unittest.main()
