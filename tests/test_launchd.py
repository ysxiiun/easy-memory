"""
隔离预览、安装和只读装载判断；绝不操作实际 launchd 服务。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import os
import plistlib
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

from easy_memory.diagnostics import check_scheduler
from easy_memory.launchd import LABEL, build_plist, install_launchd
from tests.support import IsolatedTest


class LaunchdTest(IsolatedTest):

    """
    验证 XML 契约、显式应用范围以及可注入的只读探针。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_preview_and_apply_do_not_load_or_copy_secrets(self):
        """
        生成合法且不含凭证的 XML，apply 仅替换本次临时目标。

        @return 无。
        """
        cfg, _ = self.memory(schedule={"interval_seconds": 42})
        w = self.ws
        directory = w.user / "Library/LaunchAgents"
        secret = secrets.token_hex(19)
        exe = Path(sys.executable).resolve()
        with patch.dict(os.environ, {"EMEM_FIXTURE_KEY": secret}), \
             patch("subprocess.run", side_effect=AssertionError("must not call launchctl")):
            xml = build_plist(cfg, exe)
            self.assertEqual(install_launchd(cfg, directory=directory, executable=exe), xml)
            self.assertFalse(directory.exists())
            target = install_launchd(cfg, apply=True, directory=directory, executable=exe)
        path = directory / (LABEL + ".plist")
        self.assertEqual(target, {"path": str(path), "loaded": False})
        self.assertEqual(path.read_bytes(), xml)
        self.assertNotIn(secret.encode(), xml)
        parsed = plistlib.loads(xml)
        self.assertEqual(parsed["Label"], "io.easy-memory.sync")
        self.assertEqual(parsed["ProgramArguments"], [str(exe), "--home", str(w.home), "sync"])
        self.assertEqual(parsed["StartInterval"], 42)
        self.assertEqual(parsed["WorkingDirectory"], str(w.home))
        self.assertEqual(parsed["StandardOutPath"], str(w.home / "logs/launchd.stdout.log"))
        self.assertEqual(parsed["StandardErrorPath"], str(w.home / "logs/launchd.stderr.log"))
        self.assertIs(parsed["RunAtLoad"], True)

    def test_cli_writes_only_to_isolated_launchagents_and_probe(self):
        """
        真实 CLI 预览无文件，显式写入临时 HOME；只读 probe 不改 plist。

        @return 无。
        """
        self.memory()
        w = self.ws
        xml = w.call("install-launchd", as_json=False)[1]
        self.assertTrue(Path(plistlib.loads(xml)["ProgramArguments"][0]).is_absolute())
        directory = w.user / "Library/LaunchAgents"
        self.assertFalse(directory.exists())
        for flag in ("--a", "--app", "--unknown"):
            with self.subTest(flag=flag):
                self.assertEqual(w.call("install-launchd", flag, expected=2)[0]["error"]["code"], "E_USAGE")
                self.assertFalse(directory.exists())
        with patch("easy_memory.diagnostics._probe_launchctl", side_effect=AssertionError("isolated HOME must not probe")):
            self.assertEqual(check_scheduler()["state"], "missing")
        self.assertEqual(check_scheduler(directory=directory, probe=lambda _: (True, 7)),
                         {"plist_exists": False, "loaded": True, "last_exit_code": 7, "state": "loaded"})
        if sys.platform == "darwin":
            result = w.call("install-launchd", "--apply")[0]
            self.assertEqual(Path(result["path"]).parent, directory)
            expected = {"plist_exists": True, "loaded": True, "last_exit_code": 27, "state": "loaded"}
            calls = []

            def probe(label):
                """
                仅读报告本次测试期望的调度状态，记录固定标签。

                @param label 应查询的服务标签。
                @return 已装载且上次退出非零。
                """
                calls.append(label)
                return True, 27

            self.assertEqual(check_scheduler(directory=directory, probe=probe), expected)
            self.assertEqual(calls, [LABEL])
            self.assertEqual(check_scheduler(directory=directory, probe=lambda _: (False, None))["state"], "not_loaded")
