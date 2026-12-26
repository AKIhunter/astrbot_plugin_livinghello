import json
import unittest
from unittest.mock import Mock
from images.execution_audit import observe, KEY
from reply.guard_turn_output import TurnOutput, LOCAL_REPLY, IMAGE_JOB
import test_image_generation as fx


def event():
    e = fx.Event()
    e.set_extra('livingemotion:request_decision', {'data': {'decision': 'accept', 'kind': 'lookup'}})
    return e


CASES = [
    (['agent_done'], 'accepted_no_image_tool_review'),
    (['ack', 'agent_done'], 'ack_without_tool_call'),
    (['tool', 'agent_done'], 'tool_called_without_job'),
    (['tool', 'ack', 'started', 'finished'], 'job_without_api_call'),
    (['tool', 'ack', 'api_start', 'api_failed', 'finished'], 'api_failed_after_ack'),
    (['tool', 'ack', 'api_start', 'finished'], 'api_result_unknown'),
    (['tool', 'api_start', 'api_success', 'finished'], 'api_success_without_delivery'),
    (['tool', 'api_start', 'api_success', 'unknown', 'finished'], 'delivery_unknown'),
    (['tool', 'api_start', 'api_success', 'sent', 'agent_done', 'finished'], 'delivered'),
]


class ExecutionAuditTests(unittest.TestCase):
    def test_states(self):
        for phases, state in CASES:
            with self.subTest(phases=phases):
                e = event()
                e.set_extra('_livinghello_early_ack', True)
                for phase in phases:
                    observe(e, phase)
                f = e.get_extra(KEY)
                self.assertEqual(f['state'], state)
                self.assertFalse(f['correction_attempted'])
                self.assertEqual(f['ack_sent'], 'ack' in phases)

    def test_receipt_and_pending(self):
        e = event()
        job = {'status': 'running', 'reservation': 'SECRET', 'prompt': 'SECRET'}
        e.set_extra(IMAGE_JOB, job)
        e.set_extra(LOCAL_REPLY, {'job': job, 'delivery': Mock(done=lambda: False), 'status': 'prepared'})
        observe(e, 'tool')
        TurnOutput.settle_text(e, True)
        observe(e, 'agent_done')
        f = e.get_extra(KEY)
        self.assertTrue(f['ack_sent'])
        self.assertEqual(f['state'], 'pending')
        self.assertTrue(f['quota_reserved'])
        self.assertNotIn('SECRET', json.dumps(f))

    def test_refusal_and_duplicates(self):
        e = event()
        e.get_extra('livingemotion:request_decision')['data'].update(decision='refuse', strength='hard')
        observe(e, 'tool')
        observe(e, 'tool')
        self.assertTrue(e.get_extra(KEY)['duplicate_execution_attempt'])
        self.assertTrue(e.get_extra(KEY)['refused_but_tool_called'])
        self.assertFalse(e.get_extra(KEY)['api_calls'])
        observe(None, 'agent_done')


class Integration(unittest.IsolatedAsyncioTestCase):
    setUp = fx.ImageGenerationTests.setUp

    async def test_tool_to_background_receipt(self):
        from images.guard_image_tool import GenerateImageTool
        self.plugin.config = {'coupling_livingemotion_enabled': False}
        self.plugin._livinghello_detached_enabled = True
        self.plugin._clear_reply_turn = Mock()
        e = event()
        tool = GenerateImageTool(service=self.service)
        await tool.call(e, prompt='一只猫')
        await tool.call(e, prompt='一只猫')
        self.assertEqual(e.get_extra(KEY)['tool_calls'], 2)
        self.assertEqual(e.get_extra(IMAGE_JOB)['status'], 'prepared')
        self.service.start_image_job(e)
        await e.get_extra('_livinghello_image_task')
        self.service._request.assert_awaited_once()
        self.assertEqual(e.get_extra(KEY)['state'], 'delivered')
        with self.service._connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM calls').fetchone()[0], 1)

    async def test_actual_prepare(self):
        self.plugin.config = {'coupling_livingemotion_enabled': False}
        e = event()
        await self.service.prepare_image_job(e, '一只猫', False)
        observe(e, 'agent_done')
        self.assertEqual(e.get_extra(KEY)['state'], 'pending')
        self.assertTrue(e.get_extra(KEY)['quota_reserved'])
        self.service._request.assert_not_awaited()
