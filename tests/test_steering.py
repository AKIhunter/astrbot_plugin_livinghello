"""steering 收紧：只有同 owner 且在碎片窗口内才允许打断当前主轮。"""
import unittest
from types import SimpleNamespace

from integrations.guard_steering import bind_current, decision


class Event:
    unified_msg_origin = "offline:group:steering"

    def __init__(self, sender, received=0.0, owner=None):
        self.sender = sender
        self.extra = {"_livinghello_received_at": received}
        if owner is not None:
            self.extra["_livinghello_fragment_owner_sender"] = owner

    def get_sender_id(self):
        return self.sender

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value


class Turn:
    def __init__(self, event):
        self.input = SimpleNamespace(event=event)
        self.calls = []

    def steer(self, input):
        self.calls.append(input)
        return "receipt"


def plugin(window=3.0):
    return SimpleNamespace(engine=SimpleNamespace(fragment_wait=lambda: window))


def context(turn, subagent=False):
    return SimpleNamespace(
        context=SimpleNamespace(_output_turn=turn, is_subagent=subagent))


class SteeringTests(unittest.TestCase):
    def bind(self, active, window=3.0, subagent=False):
        turn = Turn(active)
        bound = bind_current(active, context(turn, subagent), plugin(window))
        return turn, bound

    def test_same_owner_inside_fragment_window_interrupts(self):
        active = Event("alice", 100.0)
        turn, bound = self.bind(active)
        self.assertTrue(bound)
        incoming = Event("alice", 101.5)
        self.assertEqual(turn.steer(SimpleNamespace(event=incoming)), "receipt")
        self.assertEqual(len(turn.calls), 1)
        self.assertEqual(incoming.get_extra("_livinghello_steer_reason"),
                         "same_owner_in_window")

    def test_other_sender_does_not_interrupt_and_returns_none(self):
        active = Event("alice", 100.0)
        turn, _ = self.bind(active)
        incoming = Event("bob", 101.0)
        self.assertIsNone(turn.steer(SimpleNamespace(event=incoming)))
        self.assertEqual(turn.calls, [])
        self.assertEqual(incoming.get_extra("_livinghello_steer_reason"),
                         "sender_mismatch")

    def test_same_owner_outside_window_does_not_interrupt(self):
        active = Event("alice", 100.0)
        turn, _ = self.bind(active)
        incoming = Event("alice", 104.0)
        self.assertIsNone(turn.steer(SimpleNamespace(event=incoming)))
        self.assertEqual(incoming.get_extra("_livinghello_steer_reason"),
                         "outside_window")

    def test_owner_comes_from_fragment_batch_not_event_sender(self):
        # 普通碎片批不按发送者分；owner 以封批时写入的最后一条发送者为准。
        active = Event("alice", 100.0, owner="bob")
        turn, _ = self.bind(active)
        self.assertEqual(
            turn.steer(SimpleNamespace(event=Event("bob", 101.0))), "receipt")
        self.assertIsNone(
            turn.steer(SimpleNamespace(event=Event("alice", 101.0))))

    def test_disabled_fragment_window_never_interrupts(self):
        active = Event("alice", 100.0)
        turn, _ = self.bind(active, window=0)
        incoming = Event("alice", 100.1)
        self.assertIsNone(turn.steer(SimpleNamespace(event=incoming)))
        self.assertEqual(incoming.get_extra("_livinghello_steer_reason"),
                         "window_disabled")

    def test_missing_window_anchor_never_interrupts(self):
        active = Event("alice", 100.0)
        active.extra.pop("_livinghello_received_at")
        turn, _ = self.bind(active)
        incoming = Event("alice", 101.0)
        self.assertIsNone(turn.steer(SimpleNamespace(event=incoming)))
        self.assertEqual(incoming.get_extra("_livinghello_steer_reason"),
                         "window_missing")

    def test_same_event_is_not_steered(self):
        active = Event("alice", 100.0)
        allowed, reason = decision(plugin(), active, active)
        self.assertFalse(allowed)
        self.assertEqual(reason, "same_event")

    def test_subagent_turn_is_not_bound(self):
        active = Event("alice", 100.0)
        turn, bound = self.bind(active, subagent=True)
        self.assertFalse(bound)
        self.assertEqual(
            turn.steer(SimpleNamespace(event=Event("bob", 100.5))), "receipt")

    def test_bind_is_idempotent(self):
        active = Event("alice", 100.0)
        turn = Turn(active)
        run_context = context(turn)
        self.assertTrue(bind_current(active, run_context, plugin()))
        self.assertTrue(bind_current(active, run_context, plugin()))
        turn.steer(SimpleNamespace(event=Event("alice", 101.0)))
        self.assertEqual(len(turn.calls), 1)

    def test_host_rejection_is_reported(self):
        active = Event("alice", 100.0)
        turn = Turn(active)
        turn.steer = lambda input: None
        self.assertTrue(bind_current(active, context(turn), plugin()))
        incoming = Event("alice", 101.0)
        self.assertIsNone(turn.steer(SimpleNamespace(event=incoming)))
        self.assertEqual(incoming.get_extra("_livinghello_steer_reason"),
                         "host_rejected")


if __name__ == "__main__":
    unittest.main()
