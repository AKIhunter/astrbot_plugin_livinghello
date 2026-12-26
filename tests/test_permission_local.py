import unittest
from unittest.mock import patch, Mock
import test_image_generation as fixture

class PermissionTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.ImageGenerationTests.setUp

    async def test_no_coupling(self):
        self.plugin.config = {'coupling_livingemotion_enabled':False}
        self.context.get_registered_star = Mock(return_value=None)
        event = fixture.Event()
        await self.service.prepare_image_job(event,'一只猫',False)
        self.assertNotIn(('astrbot_plugin_livingemotion',), [c.args for c in self.context.get_registered_star.call_args_list])
        self.assertEqual(event.extra['_livinghello_image_job']['status'],'prepared')

    async def test_missing(self):
        self.plugin.config = {'coupling_livingemotion_enabled':True}
        self.context.get_registered_star = lambda name: None
        event = fixture.Event()
        await self.service.prepare_image_job(event,'一只猫',False)
        job = event.extra['_livinghello_image_job']
        self.assertEqual(job['permission_reason'],'relationship_unavailable')
        self.assertEqual(job['status'],'refused')
        self.service._request.assert_not_awaited()

    async def test_reasons(self):
        self.plugin.config = {'coupling_livingemotion_enabled':True}
        for reason in ['relationship_probability','hard_gate:privacy']:
            event = fixture.Event(mid=reason)
            with patch('images.guard_image_settings.image_permission',return_value={'allowed':False,'reason':reason}):
                await self.service.prepare_image_job(event,'一只猫',False)
            self.assertEqual(event.extra['_livinghello_image_job']['permission_reason'],reason)
            self.service._request.assert_not_awaited()
