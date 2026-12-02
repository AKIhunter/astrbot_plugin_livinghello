"""真实宿主包路径导入回归。

AstrBot 以 ``data.plugins.<plugin>`` 包路径加载插件；这里复现该路径，
确保 main、根目录 event_compat 和子包导入不依赖测试时注入的 sys.path。
"""
import importlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "data.plugins.astrbot_plugin_LivingHello"


class PluginPackageImportTests(unittest.TestCase):
    def test_loads_from_host_package_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugins = Path(tmp) / "data" / "plugins"
            plugins.mkdir(parents=True)
            (plugins / "astrbot_plugin_LivingHello").symlink_to(ROOT, target_is_directory=True)
            sys.path.insert(0, tmp)
            try:
                module = importlib.import_module(f"{PACKAGE}.main")
                self.assertTrue(hasattr(module, "Main"))
                self.assertEqual(module.PLUGIN_NAME, "astrbot_plugin_LivingHello")

                compat = importlib.import_module(f"{PACKAGE}.event_compat")
                self.assertTrue(callable(compat.set_extra))

                delivery = importlib.import_module(
                    f"{PACKAGE}.reply.guard_reply_delivery"
                )
                self.assertTrue(callable(delivery.set_compat_extra))
            finally:
                for name in list(sys.modules):
                    if name == "data" or name.startswith(f"{PACKAGE}"):
                        sys.modules.pop(name, None)
                sys.path.remove(tmp)


if __name__ == "__main__":
    unittest.main()
