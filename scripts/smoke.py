"""
通过真实 CLI 子进程验证从初始化、采集及蒸馏到遗忘和恢复的完整闭环。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import hashlib
import plistlib
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.support import T3Fixture, TemporaryWorkspace


def run_emem(workspace: TemporaryWorkspace, *command: str, **options):
    """
    用隔离子进程调用真实模块 CLI，而不是应用内部函数。

    @param workspace 本次仓内临时环境。
    @param command CLI 子命令及参数。
    @param options 可选退出码、输出格式或环境覆盖。
    @return 结构化文档及原始输出。
    """
    return workspace.call(*command, **options)


def assert_home_isolation(workspace: TemporaryWorkspace, plist: dict) -> None:
    """
    验证应用受管数据和 plist 目标均留在本次临时根，未安装服务。

    @param workspace 本次临时根及所有声明的运行路径。
    @param plist 默认预览生成的配置对象。
    @return 无。
    """
    for path in (workspace.home, workspace.user, workspace.tmp, workspace.source, workspace.project):
        assert path.resolve().is_relative_to(workspace.root)
    assert plist["WorkingDirectory"] == str(workspace.home)
    assert all(Path(plist[key]).is_relative_to(workspace.home) for key in ("StandardOutPath", "StandardErrorPath"))
    assert not (workspace.user / "Library" / "LaunchAgents").exists()
    assert not (workspace.user / ".easy-memory").exists()


def main() -> int:
    """
    使用伪 T3 和独立 HOME 验证 Schema v3、默认本地路线、简报与整理回执预算。

    @return 零表示全部断言成立。
    @throws AssertionError CLI 回执、落库或隔离性不满足契约。
    """
    with tempfile.TemporaryDirectory(prefix=".emem-smoke-", dir=ROOT) as root:
        w = TemporaryWorkspace(Path(root))
        commands = 0

        def run(*args: str, **options):
            """
            统计实际运行的 CLI 命令数并返回其原始与结构化结果。

            @param args 子命令及参数。
            @param options 传给子进程断言的附加选项。
            @return 命令结果和输出字节。
            """
            nonlocal commands
            commands += 1
            return run_emem(w, *args, **options)

        fixture = T3Fixture(w.source, w.project)
        with closing(fixture.con):
            fixture.thread(at=time.time_ns() // 1_000_000 - 1_500_000)
            fixture.thread("thread:import:excluded", at=time.time_ns() // 1_000_000 - 1_500_000,
                           text="发布前必须输出无关内容")
        initialized = run("init")[0]
        assert initialized["created"] and initialized["schema_version"] == 3
        assert w.query("SELECT version FROM schema_migrations ORDER BY version") == [(1,), (2,), (3,)]
        empty = run("brief")[0]
        assert empty["state"] == "empty" and empty["model_fallbacks"] == []
        for file in (w.db, w.home / "config.toml", w.home / "rules/L0.md", w.home / "views/global/preferences.md"):
            assert file.is_file()
        w.configure(distill={"provider": "rule_only"})
        before = w.snapshot()
        assert run("scan", "--dry-run")[0]["dry_run"]
        assert w.snapshot() == before
        assert run("scan")[0]["queued"] == 0
        scan = run("scan")[0]
        assert scan["queued"] == 1 and scan["skipped"]["remote_import"] == 1
        before = w.snapshot()
        assert run("distill", "--dry-run", "--limit", "1")[0]["selected"] == 1
        assert w.snapshot() == before
        result, _ = run("distill", "--limit", "1")
        assert result["facts_created"] == 1 and result["provider_calls"] == 0
        rendered, _ = run("render")
        assert rendered["revision"] == rendered["rendered_revision"]
        for pattern in ("rules/L0.md", "views/daily/*.md", "views/projects/*/INDEX.md", "views/global/preferences.md"):
            assert list(w.home.glob(pattern)), pattern
        l0 = (w.home / "rules/L0.md").read_bytes()
        assert len(l0) == 576 and l0.endswith(b"\n") and not l0.endswith(b"\n\n")
        assert hashlib.sha256(l0).hexdigest() == "2e4de4e433eaae2b4e117e4851fa2619559139f9156f566e223b38a165ab6dbe"
        before = w.snapshot()
        pending = run("brief")[0]
        assert pending["state"] == "pending" and pending["health_warning"]["code"] == "never_synced"
        project_entry, = pending["projects"]
        key = project_entry["project"]
        preview, raw = run("compact", "--dry-run", "--force")
        assert preview["due"] == 2 and preview["refreshed"] == preview["estimated_provider_calls"] == 0
        assert len(raw) <= 16000 and w.snapshot() == before
        initial = run("compact")[0]
        assert (initial["provisional"], initial["refreshed"]) == (1, 1)
        assert run("brief", "--project", key)[0]["mode"] == "provisional"
        assert run("brief", "--global")[0]["mode"] == "local"
        assert w.query("SELECT count(*) FROM brief_baseline") == [(0,)]
        compacted = run("compact", "--force")[0]
        assert compacted["refreshed"] == 2 and compacted["provider_calls"] == 0
        for selection in (("--global",), ("--cwd", str(w.project)), ("--project", key)):
            brief, raw = run("brief", *selection)
            assert brief["state"] == "ready" and brief["mode"] == "local" and len(raw) <= 40000
            assert "projects" not in brief and "发布前必须保留检查记录" in raw.decode()
        brief_paths = (w.home / "views/global/BRIEF.md", w.home / "views/projects" / key / "BRIEF.md")
        assert all(path.is_file() for path in brief_paths)
        overview, _ = run("projects", "--limit", "1")
        project, = overview["items"]
        assert project["project_name"] == "演示工程" and project["active_facts"] == 1 and project["kinds"] == {"rule": 1}
        latest, raw = run("recent", "--project", project["project"], "--kind", "rule", "-k", "1")
        item, = latest["items"]
        assert item["project_name"] == project["project_name"] and item["origin"] == "rule_only" and len(raw) <= 12000
        assert overview["health_warning"]["code"] == latest["health_warning"]["code"] == "never_synced"
        found, raw = run("search", "发布", "--cwd", str(w.project), "-k", "3")
        assert len(raw) <= 8000 and len(found["items"]) == 1
        assert found["health_warning"]["code"] == "never_synced"
        match, = found["items"]
        original = match["public_id"]
        assert match == {k: v for k, v in item.items() if k != "origin"}
        assert match["status"] == "active" and match["estimated_tokens"] > 0
        near, raw = run("timeline", original)
        assert near["anchor"] == match and len(raw) <= 8000
        detail, raw = run("show", original)
        assert detail["evidence"][0]["thread_id"] == "thread-01" and len(raw) <= 16000
        assert detail["version_chain"] == [original] and not (detail["more_versions"] or detail["more_evidence"])
        assert detail["project_name"] == project["project_name"]
        assert detail["body"] == "发布前必须保留检查记录"
        old_text, new_text = "冒烟独立待纠偏标记 smokeOriginal", "冒烟独立待遗忘标记 smokeReplacement"
        added = run("add", old_text, "--kind", "rule", "--cwd", str(w.project))[0]["public_id"]
        run("compact", "--force")
        assert all(old_text in path.read_text() for path in brief_paths)
        replaced = run("correct", added, new_text)[0]["new_id"]
        assert replaced != added and run("show", added)[0]["status"] == "superseded"
        assert not any(path.exists() for path in brief_paths)
        run("compact", "--force")
        assert all(new_text in path.read_text() and old_text not in path.read_text() for path in brief_paths)
        forgotten = run("forget", replaced)[0]
        assert forgotten["forgotten_versions"] == 2 and forgotten["rendered"]
        assert not any(path.exists() for path in brief_paths)
        assert w.query("SELECT project_id FROM briefs WHERE instr(brief_json,?) OR instr(brief_json,?)",
                       (old_text, new_text)) == []
        assert run("show", replaced, expected=6)[0]["error"]["code"] == "E_NOT_FOUND"
        synced = run("sync")[0]
        assert {"scan", "distill", "compact", "render"} <= synced.keys()
        assert synced["distill"]["facts_created"] == 0 and not synced["degraded"]
        assert synced["distill"]["provider_calls"] == synced["compact"]["provider_calls"] == 0
        assert synced["distill"]["filtered_reasons"] == synced["compact"]["filtered_reasons"] == {}
        assert synced["render"]["revision"] == synced["render"]["rendered_revision"]
        assert old_text not in run("brief")[1].decode() and new_text not in run("brief")[1].decode()
        active = run("search", "发布", "--cwd", str(w.project))[0]
        assert "health_warning" not in active and [row["public_id"] for row in active["items"]] == [original]
        status = run("status")[0]
        assert status["sync"]["state"] == "healthy" and status["health_warning"] is None
        assert status["model_fallbacks"] == []
        assert status["models"] == {stage: {"primary": "", "fallback": ""} for stage in ("distill", "compact")}
        assert run("budget")[0]["day"]["calls"] == 0
        diagnostic = run("doctor")[0]
        assert diagnostic["source"]["error"] is None and diagnostic["provider"]["name"] == "rule_only"
        xml = run("install-launchd", as_json=False)[1]
        assert_home_isolation(w, plistlib.loads(xml))
        assert w.query("PRAGMA integrity_check") == [("ok",)]
        assert w.query("PRAGMA foreign_key_check") == []
        facts = w.query("SELECT id FROM facts WHERE status='active'")
        assert facts == w.query("SELECT rowid FROM facts_fts") == w.query("SELECT rowid FROM facts_cjk_fts")
        assert w.query("SELECT count(*) FROM usage_ledger") == [(0,)]
        count = w.query("SELECT count(*) FROM tombstones")[0][0]
        assert count == 4
        print(f"SMOKE_OK commands={commands} facts={len(facts)} provider_calls=0 tombstones={count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
