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
from easy_memory.distillers import make_distiller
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

    def test_default_distill_and_budget_limits(self):
        """
        初始配置仅对日月调用次数设置预算上限，保留单次蒸馏额度与熔断默认值。

        @return 无。
        """
        w = self.ws
        self.assertEqual(w.call("init")[0]["schema_version"], 3)
        cfg = load_config(w.home)
        self.assertEqual(cfg.distill["provider"], "rule_only")
        self.assertEqual(cfg.deprecated_keys, ())
        self.assertNotIn("external_projects", cfg.distill)
        self.assertFalse({"radar_days", "radar_projects"} & cfg.render.keys())
        self.assertEqual((cfg.limits.max_evidence, cfg.limits.max_candidates), (12, 12))
        self.assertEqual((cfg.limits.max_input_tokens, cfg.limits.max_output_tokens, cfg.limits.max_response_bytes),
                         (48000, 8192, 262144))
        self.assertEqual(cfg.budget, {
            "daily_calls": 200, "monthly_calls": 3000,
            "daily_input_tokens": 0, "daily_output_tokens": 0,
            "monthly_input_tokens": 0, "monthly_output_tokens": 0,
            "daily_cost_micro_cny": 0, "monthly_cost_micro_cny": 0,
            "input_micro_cny_per_million_tokens": 0, "output_micro_cny_per_million_tokens": 0,
            "failure_threshold": 3, "cooldown_seconds": 3600,
        })

    def test_stage_models_resolve_both_providers_without_editing_source_settings(self):
        """
        双供应商保持旧模型兼容，独立解析四槽位并保留精确模型名和显式旧冷却。

        @return 无。
        """
        w = self.ws
        w.call("init")
        legacy = {"distill": {"primary": "legacy（大写A）", "fallback": ""},
                  "compact": {"primary": "legacy（大写A）", "fallback": ""}}
        explicit = {"distill": {"primary": "首选（A）", "fallback": "首选（a）"},
                    "compact": {"primary": "备用范围（C）", "fallback": "备用范围（D）"}}
        cases = (({"model": "legacy（大写A）", "distill_model": "   "}, legacy),
                 ({"distill_model": "首选（A）", "distill_fallback_model": "首选（a）",
                   "compact_model": "备用范围（C）", "compact_fallback_model": "备用范围（D）"}, explicit),
                 ({"distill_model": "首选（A）", "distill_fallback_model": "首选（A）",
                   "compact_model": "   ", "compact_fallback_model": "首选（A）"},
                  {stage: {"primary": "首选（A）", "fallback": ""} for stage in explicit}),
                 ({"distill_model": "首选（A）", "distill_fallback_model": "备用（B）"},
                  {"distill": {"primary": "首选（A）", "fallback": "备用（B）"},
                   "compact": {"primary": "首选（A）", "fallback": ""}}))
        for provider in ("qoder_cli", "openai_compatible"):
            for settings, expected in cases:
                with self.subTest(provider=provider, settings=settings):
                    cfg = w.configure(distill={"provider": provider, provider: settings}, budget={"cooldown_seconds": 21600})
                    before = cfg.distill[provider].copy()
                    target = make_distiller(cfg, model=expected["compact"]["primary"])
                    self.assertEqual(target.model, expected["compact"]["primary"])
                    self.assertEqual(cfg.distill[provider], before)
                    self.assertEqual(cfg.models, expected)
                    self.assertEqual(cfg.budget["cooldown_seconds"], 21600)

    def test_deprecated_keys_are_ignored_without_rewriting_config(self):
        """
        历史键不参与范围及 L0 计算，诊断只返回键名，未知键仍严格拒绝。

        @return 无。
        """
        w = self.ws
        w.call("init")
        old_l0 = file_stamp(w.home / "rules/L0.md")
        for value in ([], ["historical-project"], ["*"], {"unused": -1}):
            cfg = w.configure(distill={"external_projects": value}, render={"radar_days": -3, "radar_projects": "unused"})
            self.assertEqual(cfg.deprecated_keys, ("distill.external_projects", "render.radar_days", "render.radar_projects"))
            before = file_stamp(w.home / "config.toml")
            diagnostic, raw = w.call("doctor")
            self.assertEqual(diagnostic["config"]["deprecated_keys"], list(cfg.deprecated_keys))
            self.assertEqual(diagnostic["provider"]["external_scope"], "disabled")
            self.assertNotIn("authorized_projects", diagnostic["provider"])
            self.assertNotIn(b"historical-project", raw)
            w.call("init")
            w.call("render")
            self.assertEqual(file_stamp(w.home / "config.toml"), before)
            self.assertEqual(file_stamp(w.home / "rules/L0.md"), old_l0)
        for content in ("distill = 7\n", "[render]\nunknown_option = 7\n", "external_projects = []\n"):
            (w.home / "config.toml").write_text(content, encoding="utf-8")
            self.assertEqual(w.call("brief", expected=2)[0]["error"]["code"], "E_CONFIG")

    def test_distill_accepts_twenty_candidates_but_not_twenty_one(self):
        """
        扩大候选数上限不改变证据数限制，旧配置中的显式限额仍生效。

        @return 无。
        """
        self.ws.call("init")
        cfg = self.ws.configure(distill={"max_candidates": 20})
        self.assertEqual(cfg.limits.max_candidates, 20)
        prior = self.ws.configure(distill={"max_candidates": 4, "max_input_tokens": 6000, "max_output_tokens": 1024})
        self.assertEqual((prior.limits.max_candidates, prior.limits.max_input_tokens, prior.limits.max_output_tokens),
                         (4, 6000, 1024))
        for overrides in ({"max_candidates": 21}, {"max_candidates": 0}, {"max_evidence": 13}):
            with self.subTest(overrides=overrides), self.assertRaises(EmemError) as raised:
                self.ws.configure(distill=overrides)
            self.assertEqual(raised.exception.code, "E_CONFIG")

    def test_explicit_historical_and_wide_token_limits_survive_init(self):
        """
        缺省值改变不会覆盖旧显式限额，也不收紧现有宽配额范围。

        @return 无。
        """
        w = self.ws
        w.call("init")
        for input_tokens, output_tokens in ((12000, 2048), (200000, 32768), (200001, 32769)):
            with self.subTest(input_tokens=input_tokens, output_tokens=output_tokens):
                w.configure(distill={"max_input_tokens": input_tokens, "max_output_tokens": output_tokens})
                before = file_stamp(w.home / "config.toml")
                w.call("init")
                limits = load_config(w.home).limits
                self.assertEqual((limits.max_input_tokens, limits.max_output_tokens), (input_tokens, output_tokens))
                self.assertEqual(file_stamp(w.home / "config.toml"), before)

    def test_budget_caps_accept_zero_and_reject_negative_values(self):
        """
        允许显式关闭日月调用和 token 限额，拒绝负限额及零值熔断或单次额度。

        @return 无。
        """
        w = self.ws
        w.call("init")
        caps = dict.fromkeys(("daily_calls", "monthly_calls", "daily_input_tokens", "daily_output_tokens",
                              "monthly_input_tokens", "monthly_output_tokens"), 0)
        cfg = w.configure(budget=caps)
        self.assertEqual({key: cfg.budget[key] for key in caps}, caps)
        invalid = [("budget", key, -1) for key in caps] + [
            ("budget", "failure_threshold", 0), ("budget", "cooldown_seconds", 0),
            ("distill", "max_input_tokens", 0), ("distill", "max_output_tokens", 0),
        ]
        for table, key, value in invalid:
            with self.subTest(table=table, key=key):
                with self.assertRaises(EmemError) as raised:
                    w.configure(**{table: {key: value}})
                self.assertEqual(raised.exception.code, "E_CONFIG")
                self.assertEqual(raised.exception.details["field"], f"{table}.{key}")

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
