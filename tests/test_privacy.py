"""
在独立临时 Git 树执行真实公开仓检查器，阻断合成泄漏及被忽略的运行文件。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import uuid
from contextlib import closing

from tests.support import ROOT, IsolatedTest


class PrivacyTest(IsolatedTest):

    """
    用合成标记验证检查器的阳性、阴性和诊断不泄漏。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def repository(self):
        """
        布置模拟公开树和 Git 索引边界，永不访问个人 Git 配置。

        @return 本次临时仓的路径。
        """
        root = self.ws.project
        subprocess.run(["git", "init", "--quiet", str(root)], env={**self.ws.env, "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_CONFIG_GLOBAL": os.devnull}, capture_output=True, timeout=10, check=True)
        for name in ("scripts", "src/easy_memory", "tests", "docs"):
            (root / name).mkdir(parents=True)
        shutil.copyfile(ROOT / "scripts/check_public.py", root / "scripts/check_public.py")
        (root / ".gitignore").write_text("*.sqlite\n*.log\n.env\n", encoding="utf-8")
        (root / "pyproject.toml").write_text("[project]\ndependencies = []\n", encoding="utf-8")
        (root / "src/easy_memory/defaults.toml").write_text('[distill]\nprovider = "rule_only"\n', encoding="utf-8")
        return root

    def check(self, root, *, user="fixture-account"):
        """
        使用标准入口和模拟用户执行原检查脚本。

        @param root 独立 Git 仓。
        @param user 可选合成账号，不继承真实用户名。
        @return 子进程状态和输出。
        """
        return subprocess.run([sys.executable, "-B", str(root / "scripts/check_public.py")], cwd=root,
                              env={**self.ws.env, "USER": user}, capture_output=True, timeout=15, text=True, check=False)

    def test_no_findings_for_public_inputs(self):
        """
        常规 fixture、保留示例域名及未批准目录不会误报或遍历。

        @return 无。
        """
        root = self.repository()
        (root / "docs/guide.md").write_text("使用 https://example.invalid/v1 与 ~/example。\n", encoding="utf-8")
        (root / "tests/filter.py").write_text("import unittest\n", encoding="utf-8")
        (root / "src/easy_memory/module.py").write_text("from pathlib import Path\n", encoding="utf-8")
        (root / "private.log").write_text(secrets.token_hex(24), encoding="utf-8")
        result = self.check(root)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "PUBLIC_CHECK_OK files=7\n", ""))

    def test_rejects_brief_views_and_deprecated_default_independently(self):
        """
        即使规则供应商不变，也不能把已废弃配置或两级简报放入公开树。

        @return 无。
        """
        root = self.repository()
        (root / ".gitignore").write_text("*[Bb][Rr][Ii][Ee][Ff].md\n", encoding="utf-8")
        for name in ("docs/BRIEF.md", "tests/brief.md"):
            (root / name).write_text("测试正文", encoding="utf-8")
        (root / "src/easy_memory/defaults.toml").write_text('[distill]\nprovider = "rule_only"\nexternal_projects = []\n', encoding="utf-8")
        result = self.check(root)
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        self.assertEqual(set(result.stdout.splitlines()), {
            "src/easy_memory/defaults.toml:1:EXTERNAL_DEFAULT",
            "docs/BRIEF.md:1:RUN_ARTIFACT", "tests/brief.md:1:RUN_ARTIFACT",
        })

    def test_rejects_ignored_and_untracked_leaks_without_echoing(self):
        """
        覆盖合成个人路径、明文认证、内部标识、禁止导入和路径之外的链接。

        @return 无。
        """
        root = self.repository()
        account, secret = "fixture-" + secrets.token_hex(10), secrets.token_hex(20)
        posix = "/".join(("", "Users", account, "private"))
        windows = "\\".join(("C:", "Users", account, "private"))
        host = "audit-" + secrets.token_hex(8) + "." + "internal"
        private_id = str(uuid.uuid4())
        private_key_header = "-" * 5 + "BEGIN " + "PRIVATE KEY" + "-" * 5
        key_field = "_".join(("api", "key"))
        lines = (posix, windows, f'Authorization: Bearer {secret[:5]}', f'{key_field} = "{secret}"', private_key_header,
                 f"owner: {account}", f"service: {host}", f'thread_id = "{private_id}"', "尾随空白" + " ")
        (root / "docs/sample.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (root / "scripts/invalid.txt").write_bytes(b"\xff")
        with closing(sqlite3.connect(root / "tests/runtime.sqlite")) as con:
            con.execute("CREATE TABLE example(value)")
        (root / "docs/.env").write_text(secret, encoding="utf-8")
        hidden = self.ws.home / "outside.txt"
        hidden.parent.mkdir()
        hidden.write_text(secret, encoding="utf-8")
        (root / "docs/link.txt").symlink_to(hidden)
        (root / f"docs/{account}.md").write_text("数据", encoding="utf-8")
        (root / "pyproject.toml").write_text('[project]\ndependencies = ["not-a-real-example-package"]\n', encoding="utf-8")
        (root / "src/easy_memory/module.py").write_text("import nonstandard_and_uninstalled\n", encoding="utf-8")
        (root / "src/easy_memory/defaults.toml").write_text('[distill]\nprovider = "qoder_cli"\nexternal_projects = []\n', encoding="utf-8")
        result = self.check(root, user=account)
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        self.assertEqual(set(result.stdout.splitlines()), {
            ".public-path:1:PERSONAL_ACCOUNT", "docs/.env:1:RUN_ARTIFACT", "docs/link.txt:1:UNSAFE_PATH",
            "docs/sample.md:1:PERSONAL_ACCOUNT", "docs/sample.md:1:PERSONAL_PATH", "docs/sample.md:2:PERSONAL_ACCOUNT",
            "docs/sample.md:2:PERSONAL_PATH", "docs/sample.md:3:PLAINTEXT_SECRET", "docs/sample.md:4:PLAINTEXT_SECRET",
            "docs/sample.md:5:PLAINTEXT_SECRET", "docs/sample.md:6:PERSONAL_ACCOUNT", "docs/sample.md:7:PRIVATE_HOST",
            "docs/sample.md:8:PRIVATE_ID", "docs/sample.md:9:TRAILING_WHITESPACE", "pyproject.toml:1:PRODUCTION_DEPENDENCIES",
            "scripts/invalid.txt:1:INVALID_ENCODING", "src/easy_memory/defaults.toml:1:EXTERNAL_DEFAULT",
            "src/easy_memory/module.py:1:THIRD_PARTY_IMPORT", "tests/runtime.sqlite:1:RUN_ARTIFACT",
        })
        for marker in (account, secret, private_id, host, posix, windows):
            self.assertNotIn(marker, result.stdout)
