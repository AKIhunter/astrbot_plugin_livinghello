import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import test_image_generation as fx
from images import continuation as cont
from images.guard_image_contract import IMAGE_SUBJECT
from images.guard_image_failure import ImageRequestError
from images.guard_image_tool import GenerateImageTool
from images.guard_promise_image import generate_promise_image

PNG = b'\x89PNG\r\n\x1a\n'
A = '客厅里穿白色毛衣站在窗边'
B = '客厅里穿蓝色毛衣站在窗边'
C = '客厅里穿蓝色毛衣坐在窗边'


def event(mid='two'):
    e = fx.Event(mid)
    e.message_str = '换成蓝色' if mid == 'two' else '坐下'
    e.set_extra('_livinghello_image_persona', 'fixture')
    e.set_extra(cont.CID, 'conv1')
    return e


class ContinuationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        f = fx.ImageGenerationTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        s = self.service = f.service
        s.values.update(prompt_guard_retry_limit=2)
        folder = s.directory / 'generated_images'
        folder.mkdir()
        for name in 'abc':
            (folder / ('image-' + name + '.png')).write_bytes(PNG + name.encode())
        s.save_receipt(event('one'), dict(request_id='a', prompt=A, effective_prompt=A,
                       uses_character_card=True, path=str(folder / 'image-a.png')), 'sent', confirmed=True)
        s._request.return_value = (folder / 'image-b.png', '')
        s.prompt_text.complete = AsyncMock(return_value=json.dumps(dict(prompt=B)))

    async def call(self, s, e, **kw):
        return await GenerateImageTool(service=s).call(e, subject='previous', prompt=e.message_str, **kw)

    async def test_chain(self):
        s = self.service
        e = event()
        reply = await self.call(s, e, feedback_action='redraw')
        p = e.get_extra('_livinghello_pending_image')
        self.assertTrue(p, reply)
        self.assertEqual(s._request.await_args.args[2:], (B, (PNG + b'a', 'image/png')))
        self.assertEqual(s.used(), 0)
        await s.finish_image(e, p, 'sent', confirmed=True)
        self.assertEqual(s.used(), 1)
        s._request.return_value = (s.directory / 'generated_images/image-c.png', '')
        s.prompt_text.complete.return_value = json.dumps(dict(prompt=C))
        e2 = event('three')
        await self.call(s, e2)
        self.assertEqual(s.prompt_text.complete.await_args.args[3]['revision']['original'], B)
        self.assertEqual(s._request.await_args.args[2:], (C, (PNG + b'b', 'image/png')))
        await s.finish_image(e2, e2.get_extra('_livinghello_pending_image'), 'sent', confirmed=True)
        last = s.feedback_target(event(), None, latest=True)
        self.assertEqual(last['parent_image_id'], p['request_id'])
        self.assertEqual(last['root_image_id'], 'a')
        self.assertEqual(s.feedback_target(event(), 'a')['prompt'], A)
        self.assertEqual(s.used(), 2)

    async def test_fallback(self):
        cases = [
            (400, 'unsupported_image_input', 'provider_error', 2),
            (405, '', 'provider_error', 2),
            (404, 'model_not_found', 'provider_error', 1),
            (401, 'invalid_api_key', 'provider_error', 1),
            (500, 'upstream_error', 'result_unknown', 1),
            (451, 'content_filter', 'content_rejected', 1),
        ]
        for status, code, kind, expected in cases:
            with self.subTest(status=status, code=code):
                self.setUp()
                s = self.service
                failure = ImageRequestError(status, kind, code=code)
                s._request.side_effect = [failure, s._request.return_value]
                e = event()
                await self.call(s, e)
                self.assertEqual(s._request.await_count, expected)
                self.assertEqual(s.used(), 0)
                if expected == 2:
                    text, reference = s._request.await_args.args[2:]
                    self.assertIsNone(reference)
                    self.assertIn(A, text)
                    self.assertTrue(text.endswith(B))
                    p = e.get_extra('_livinghello_pending_image')
                    await s.finish_image(e, p, 'sent', confirmed=True)
                    self.assertEqual(s.used(), 1)
                    self.assertEqual(s.feedback_target(e, p['request_id'])['generation_mode'], 'text_unsupported')
                with s._connect() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM calls').fetchone()[0], 1)

    async def test_missing(self):
        for strict in (True, False):
            with self.subTest(strict=strict):
                self.setUp()
                s = self.service
                (s.directory / 'generated_images/image-a.png').rename(s.directory / 'generated_images/absent.png')
                e = event()
                await self.call(s, e, require_previous_image=strict)
                self.assertEqual(s._request.await_count, int(not strict))
                if not strict:
                    self.assertEqual(s._request.await_args.args[2:], (B, None))

    async def test_scope(self):
        for field in (cont.CID, '_livinghello_image_persona', 'sender'):
            with self.subTest(field=field):
                self.setUp()
                e = event()
                if field == 'sender':
                    e.get_sender_id = lambda: 'other'
                else:
                    e.set_extra(field, 'other')
                await self.call(self.service, e)
                self.service._request.assert_not_awaited()

    async def test_wire(self):
        for protocol in ('images', 'chat_images'):
            with self.subTest(protocol=protocol):
                self.setUp()
                s = self.service
                s.values['protocol'] = protocol
                del s._request
                sent = []

                class Wire:
                    def __init__(self, **kwargs):
                        pass

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        pass

                    def post(self, url, **kw):
                        sent.append((url, kw))
                        self.status = 400 if len(sent) == 1 else 200
                        self.content_length = None
                        self.content = self
                        return self

                    async def text(self):
                        return '{"error":{"code":"unsupported_image_input"}}'

                    async def iter_chunked(self, size):
                        yield json.dumps({'data': [{'b64_json': base64.b64encode(PNG + b'b').decode()}]}).encode()

                with patch.object(aiohttp, 'ClientSession', Wire):
                    e = event()
                    await self.call(s, e)
                self.assertTrue(e.get_extra('_livinghello_pending_image'))
                self.assertEqual(len(sent), 2)
                if protocol == 'images':
                    self.assertTrue(sent[0][0].endswith('/images/edits'))
                    self.assertTrue(sent[1][0].endswith('/images/generations'))
                    self.assertEqual(sent[0][1]['data']._fields[-1][-1], PNG + b'a')
                    self.assertIn(B, sent[1][1]['json']['prompt'])
                else:
                    first, last = [kw['json']['messages'][0]['content'] for _, kw in sent]
                    self.assertEqual(base64.b64decode(first[1]['image_url']['url'].split(',')[1]), PNG + b'a')
                    self.assertEqual(len(last), 1)
                    self.assertIn(B, last[0]['text'])

    async def test_budget(self):
        for strict, budget in ((True, 2), (False, 0)):
            with self.subTest(strict=strict, budget=budget):
                self.setUp()
                service = self.service
                service.values['prompt_guard_retry_limit'] = budget
                service._request.side_effect = ImageRequestError(405, 'provider_error')
                await self.call(service, event(), require_previous_image=strict)
                self.assertEqual(service._request.await_count, 1)
                self.assertEqual(service.used(), 0)

    async def test_unknown_blocks_implicit(self):
        service = self.service
        service.save_receipt(event(), dict(request_id='unconfirmed', prompt=B, uses_character_card=True), 'unknown')
        await self.call(service, event('three'))
        service._request.assert_not_awaited()
        self.assertEqual(service.feedback_target(event(), 'a')['prompt'], A)

    async def test_detached(self):
        s = self.service
        s.plugin._livinghello_detached_enabled = True
        e = event()
        await self.call(s, e, feedback_action='redraw')
        job = e.get_extra('_livinghello_image_job')
        self.assertEqual(job['status'], 'prepared')
        s._request.assert_not_awaited()
        await s.generate(e, job['prompt'], job['use_reference'], _execute=True)
        self.assertEqual(s._request.await_args.args[2:], (B, (PNG + b'a', 'image/png')))

    async def test_resume(self):
        s = self.service
        e = event()
        s.values.update(prompt_guard_retry_limit=0)
        s._request.side_effect = ImageRequestError(429, 'rate_limited', code='rate_limited')
        await self.call(s, e)
        failed = e.get_extra('_livinghello_image_failure')
        self.assertEqual(failed['prompt'], B)
        self.assertEqual(failed['kind'], 'rate_limited')
        self.assertEqual(s._request.await_count, 1)
        s.update_receipt_handoff(failed['request_id'], 'accepted', handoff_promise_id='pid')
        s._request.reset_mock(side_effect=True)
        s.context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value='conv1'))
        plugin = s.plugin
        plugin.get_deferred_image_contract = lambda: fx.Main.get_deferred_image_contract(plugin)
        plugin.generate_deferred_image = lambda *a, **kw: fx.Main.generate_deferred_image(plugin, *a, **kw)
        wake = event('scheduler')
        wake.set_extra(cont.CID, None)
        wake.set_extra('livingemotion:promise_id', 'pid')
        out = await generate_promise_image(
            plugin, wake,
            dict(promise_id='pid', attempt=1, retry_budget=2, description=B, detail=B,
                 context='', persona=''),
            resume=failed, authorize=AsyncMock(return_value=True),
            checkpoint=AsyncMock(return_value=True))
        self.assertEqual(out['status'], 'generated', out)
        self.assertEqual(s._request.await_args.args[2:], (B, (PNG + b'a', 'image/png')))
        self.assertEqual(s.used(), 0)
