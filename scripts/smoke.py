"""
通过真实 CLI 子进程验证从初始化、采集及蒸馏到遗忘和恢复的完整闭环。

@since 2026-12-28
@author Easy Coding With Qoder
"""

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
    使用伪 T3、独立 HOME 和跨进程可重复观察执行完整冒烟。

    @return 零表示全部断言成立。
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
        assert run("init")[0]["created"]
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
        assert len(l0) <= 256 and b"emem projects" in l0 and b"emem recent" in l0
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
        added = run("add", "发布前保留检查记录", "--kind", "rule", "--cwd", str(w.project))[0]["public_id"]
        replaced = run("correct", added, "发布前保留完整检查记录")[0]["new_id"]
        assert replaced != added and run("show", added)[0]["status"] == "superseded"
        forgotten = run("forget", replaced)[0]
        assert forgotten["forgotten_versions"] == 2 and forgotten["rendered"]
        assert run("show", replaced, expected=6)[0]["error"]["code"] == "E_NOT_FOUND"
        synced = run("sync")[0]
        assert synced["distill"]["facts_created"] == 0 and not synced["degraded"]
        active = run("search", "发布", "--cwd", str(w.project))[0]
        assert "health_warning" not in active and [row["public_id"] for row in active["items"]] == [original]
        assert run("status")[0]["sync"]["state"] == "healthy"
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
