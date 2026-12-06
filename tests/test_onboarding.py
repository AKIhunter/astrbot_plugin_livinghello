"""首次启用新手引导：首次安装待引导、老用户自动完成、保存后不再弹。"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from console import guard_onboarding, guard_webui
from test_gate import gate_config, plugin


class Config(dict):
    def save_config(self):
        self.saved = dict(self)


class OnboardingStateTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.data_dir = Path(self.folder.name) / "plugin_data"

    def make_plugin(self, *, first_deploy=False, config_path=None, data_dir=True):
        config = Config(gate_config())
        if first_deploy:
            config.first_deploy = True
        if config_path is not None:
            config.config_path = str(config_path)
        instance = SimpleNamespace(config=config)
        if data_dir:
            instance.data_dir = self.data_dir
        return instance

    def status_file(self):
        return self.data_dir / guard_onboarding.FILE_NAME

    def test_first_install_is_pending_and_persisted(self):
        instance = self.make_plugin(first_deploy=True)
        self.assertTrue(guard_onboarding.snapshot(instance)["pending"])
        disk = json.loads(self.status_file().read_text(encoding="utf-8"))
        self.assertEqual(disk["status"], guard_onboarding.PENDING)
        self.assertEqual(disk["source"], "first_enable")

    def test_missing_config_file_counts_as_first_install(self):
        instance = self.make_plugin(config_path=Path(self.folder.name) / "missing_config.json")
        self.assertTrue(guard_onboarding.snapshot(instance)["pending"])

    def test_existing_user_is_marked_completed_without_prompt(self):
        config_path = Path(self.folder.name) / "astrbot_plugin_LivingHello_config.json"
        config_path.write_text("{}", encoding="utf-8")
        instance = self.make_plugin(config_path=config_path)
        self.assertFalse(guard_onboarding.snapshot(instance)["pending"])
        disk = json.loads(self.status_file().read_text(encoding="utf-8"))
        self.assertEqual(disk["status"], guard_onboarding.COMPLETED)
        self.assertEqual(disk["source"], "existing_user")

    def test_close_without_save_stays_pending(self):
        instance = self.make_plugin(first_deploy=True)
        self.assertTrue(guard_onboarding.snapshot(instance)["pending"])
        # 模拟重新打开页面：重新读盘而不是复用内存状态。
        del instance._onboarding_state
        self.assertTrue(guard_onboarding.snapshot(instance)["pending"])

    def test_completed_state_wins_over_first_deploy_after_reload(self):
        instance = self.make_plugin(first_deploy=True)
        guard_onboarding.complete(instance, "config_saved")
        self.assertFalse(guard_onboarding.snapshot(instance)["pending"])
        reloaded = self.make_plugin(first_deploy=True)
        self.assertFalse(guard_onboarding.snapshot(reloaded)["pending"])


class ConsoleSaveHookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.data_dir = Path(self.folder.name) / "plugin_data"
        guard_webui._invalidate_state()

    def tearDown(self):
        guard_webui._invalidate_state()

    def make_plugin(self):
        guard = plugin(gate_config())
        guard.data_dir = self.data_dir
        guard.config = Config(guard.config)
        guard.config.first_deploy = True
        guard.engine.config = guard.config
        self.assertTrue(guard_onboarding.snapshot(guard)["pending"])
        return guard

    def assert_completed(self):
        disk = json.loads((self.data_dir / guard_onboarding.FILE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(disk["status"], guard_onboarding.COMPLETED)

    async def test_console_config_save_completes_onboarding(self):
        guard = self.make_plugin()

        async def body(**_):
            return {"fragment_wait_seconds": 4}

        with patch.object(guard_webui.request, "json", body, create=True), \
             patch.object(guard_webui, "_providers", AsyncMock(return_value=[])):
            result = await guard_webui.handle_config(guard)
        self.assertTrue(result["data"]["saved"])
        self.assertFalse(guard_onboarding.snapshot(guard)["pending"])
        self.assert_completed()

    async def test_failed_save_keeps_onboarding_pending(self):
        guard = self.make_plugin()

        def broken_save():
            raise OSError("disk full")

        guard.config.save_config = broken_save

        async def body(**_):
            return {"fragment_wait_seconds": 4}

        with patch.object(guard_webui.request, "json", body, create=True), \
             patch.object(guard_webui, "_providers", AsyncMock(return_value=[])):
            result = await guard_webui.handle_config(guard)
        self.assertEqual(result["status"], "error")
        self.assertTrue(guard_onboarding.snapshot(guard)["pending"])

    async def test_native_settings_save_completes_onboarding(self):
        guard = self.make_plugin()
        fake = SimpleNamespace(save=AsyncMock(return_value={"saved": True}))

        async def body(**_):
            return {"values": {}}

        with patch.object(guard_webui, "_native_settings", lambda _: fake), \
             patch.object(guard_webui.request, "json", body, create=True), \
             patch.object(guard_webui, "_providers", AsyncMock(return_value=[])):
            await guard_webui.handle_save_native_settings(guard)
        self.assert_completed()

    async def test_native_segments_save_completes_onboarding(self):
        guard = self.make_plugin()
        fake = SimpleNamespace(save=AsyncMock(return_value={"saved": True}))

        async def body(**_):
            return {"values": {}}

        with patch.object(guard_webui, "_native", lambda _: fake), \
             patch.object(guard_webui.request, "json", body, create=True):
            await guard_webui.handle_save_native_segments(guard)
        self.assert_completed()

    async def test_auto_profile_selection_does_not_complete_onboarding(self):
        guard = self.make_plugin()
        fake = SimpleNamespace(select_profile=AsyncMock(return_value={"saved": True}))

        async def body(**_):
            return {"config_id": "default"}

        with patch.object(guard_webui, "_native_settings", lambda _: fake), \
             patch.object(guard_webui.request, "json", body, create=True):
            await guard_webui.handle_save_native_profile(guard)
        # 页面打开时会自动记录当前原生配置，这不算用户保存配置。
        self.assertTrue(guard_onboarding.snapshot(guard)["pending"])
        disk = json.loads((self.data_dir / guard_onboarding.FILE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(disk["status"], guard_onboarding.PENDING)

    async def test_image_settings_save_completes_onboarding(self):
        guard = self.make_plugin()
        fake = SimpleNamespace(save=AsyncMock(return_value={"saved": True}))

        async def body(**_):
            return {"values": {}}

        with patch.object(guard_webui, "_image_settings", lambda _: fake), \
             patch.object(guard_webui.request, "json", body, create=True):
            await guard_webui.handle_save_image_settings(guard)
        self.assert_completed()

    async def test_state_exposes_pending_only_before_save(self):
        guard = self.make_plugin()
        with patch.object(guard_webui, "_providers", AsyncMock(return_value=[])):
            before = await guard_webui._state(guard)
        self.assertTrue(before["onboarding"]["pending"])
        guard_webui._complete_onboarding(guard, "config_saved")
        with patch.object(guard_webui, "_providers", AsyncMock(return_value=[])):
            after = await guard_webui._state(guard)
        self.assertFalse(after["onboarding"]["pending"])


if __name__ == "__main__":
    unittest.main()
