"""
校验运行根、配置权限与入口校验。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import os
import secrets
import stat

from easy_memory.config import load_config, managed_path, project_ignored, resolve_home
from easy_memory.errors import EmemError
from tests.support import IsolatedTest, file_stamp


class ConfigTest(IsolatedTest):

    """
    验证三层优先级、配置拒绝及幂等 init。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_home_precedence_and_permissions(self):
        """
        执行三个入口并检查私有目录及文件权限。

        @return 无。
        """
        w = self.ws
        default = w.user / ".easy-memory"
        explicit = w.root / "explicit"
        self.assertEqual(w.call("init", explicit_home=False, env={"EASY_MEMORY_HOME": ""})[0]["home"], str(default))
        self.assertEqual(w.call("init", explicit_home=False)[0]["home"], str(w.home))
        self.assertEqual(resolve_home(explicit), explicit)
        import subprocess
        import sys

        raw = subprocess.check_output([sys.executable, "-B", "-m", "easy_memory", "--home", str(explicit), "--json", "init"],
                                      env=w.env, cwd=w.root, timeout=10)
        self.assertEqual(json.loads(raw)["home"], str(explicit))
        for directory in (w.home, w.home / "views", w.home / "run", w.home / "views" / "daily"):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for path in (w.db, w.home / "config.toml", w.home / "rules" / "L0.md", w.home / "run" / "writer.lock"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_init_does_not_replace_existing_config(self):
        """
        保留手动配置和既有事实，不在重复初始化中覆盖。

        @return 无。
        """
        w = self.ws
        self.assertTrue(w.call("init")[0]["created"])
        w.configure(schedule={"interval_seconds": 71})
        old = file_stamp(w.home / "config.toml")
        item = w.call("add", "保留现有记录", "--global")[0]["public_id"]
        result = w.call("init")[0]
        self.assertTrue(result["existing"])
        self.assertFalse(result["created"])
        self.assertEqual(file_stamp(w.home / "config.toml"), old)
        self.assertEqual(w.call("show", item)[0]["body"], "保留现有记录")

    def test_invalid_toml_types_and_plaintext_are_rejected(self):
        """
        错误配置既不初始化、也不在 stderr 泄漏输入值。

        @return 无。
        """
        w = self.ws
        w.call("init")
        code = secrets.token_hex(16)
        for raw in ("[source", "[source]\nbatch_size=true\n", "[source]\nminimum_stable_observations=1\n",
                    "[distill.openai_compatible]\napi_key=" + json.dumps(code),
                    "[distill.openai_compatible]\napi_key_env=" + json.dumps("12" + code)):
            with self.subTest(form=raw.splitlines()[0]):
                (w.home / "config.toml").write_text(raw)
                payload, stderr = w.call("status", expected=2)
                self.assertEqual(payload["error"]["code"], "E_CONFIG")
                self.assertNotIn(code.encode(), stderr)

    def test_managed_symlink_and_ignore_patterns(self):
        """
        拒绝路径越界和软链，黑名单支持三种独立作用域。

        @return 无。
        """
        w = self.ws
        w.call("init")
        config = w.home / "config.toml"
        target = w.root / "outside.toml"
        config.rename(target)
        config.symlink_to(target)
        with self.assertRaisesRegex(EmemError, "安全"):
            load_config(w.home)
        for bad in ("../outside.toml", str(target)):
            with self.assertRaises(EmemError):
                managed_path(w.home, bad)
        for pattern in ("id:sample", "name:演示工程", "path:" + str(w.root / "proj*")):
            self.assertTrue(project_ignored([pattern], "sample", "演示工程", w.project))
        self.assertFalse(project_ignored(["id:different"], "sample", "演示工程", w.project))
