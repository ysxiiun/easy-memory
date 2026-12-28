"""
由 SQLite 单向派生 Markdown，用独立原子替换维护每份视图。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import html
import re
from collections import Counter, defaultdict

from .config import Config, managed_path
from .database import transaction
from .errors import EmemError
from .facts import VALID, enabled_projects, expire_facts
from .util import DAY_MS, as_datetime, atomic_write, canonical_json, clip_bytes, conservative_units, iso_time

L0_BUDGET = 256
L0_FIXED = "记忆仅供参考。概览：emem projects、emem recent；检索：emem search\n当前指令优先，重要结论复核。\n"
PROJECT_KEY = re.compile(r"p_[0-9a-f]{20,64}\Z")
DAY_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.md\Z")
ESCAPE = re.compile(r"([`*_[\]()!#>|\\])")


def _markdown(text: str) -> str:
    """
    渲染单行纯文本，阻止 HTML、Markdown 资源和隐藏内容注入。

    @param text 已经清洗的可见字段。
    @return 转义后的 Markdown 字面量。
    """
    plain = " ".join(ch for ch in text.split())
    return ESCAPE.sub(r"\\\1", html.escape(plain, quote=False))


def _line(row, config: Config, *, status: bool = False) -> str:
    """
    为受管视图写一条固定格式事实行。

    @param row 事实数据库行。
    @param config 本地时区配置。
    @param status 是否需要附显式历史状态。
    @return 不会创建新 Markdown 区块的单行。
    """
    label = f"{row['kind']}/{row['status']}" if status else row["kind"]
    when = iso_time(row["occurred_at"], config.tz)
    return f"- {when} · `{row['public_id']}` · {label} · {_markdown(row['body'])}\n"


def render_daily(lines, projects: dict, config: Config) -> dict[str, str]:
    """
    按自然日和项目稳定组织工作日记，历史替代明确标状态。

    @param lines 当前有效及保留的被替代事实。
    @param projects 可见项目按内部 ID 建的映射。
    @param config 日期分组及文本设置。
    @return 相对路径到完整视图内容的映射。
    """
    days = defaultdict(list)
    for row in lines:
        day = as_datetime(row["occurred_at"], config.tz).date().isoformat()
        days[day].append(row)
    result = {}
    for day, facts in sorted(days.items()):
        parts = [f"# {day}\n\n"]
        last = None
        for row in sorted(facts, key=lambda r: (projects[r["project_id"]]["project_key"], r["occurred_at"], r["public_id"])):
            pid = row["project_id"]
            if pid != last:
                parts.append(f"\n## {_markdown(projects[pid]['name'])}\n\n")
                last = pid
            parts.append(_line(row, config, status=True))
        result[f"views/daily/{day}.md"] = "".join(parts)
    return result


def render_project(project, lines, config: Config) -> str:
    """
    以固定段落显示当前决策、待续事项及规则和项目偏好。

    @param project 可见项目行。
    @param lines 当前有效事实。
    @param config 单段限制和时区。
    @return 完整项目索引。
    """
    parts = [f"# {_markdown(project['name'])}\n"]
    for title, kinds in (("当前有效决策", {"decision"}), ("待续事项", {"task"}), ("规范来源", {"rule", "preference"})):
        parts.append(f"\n## {title}\n\n")
        chosen = [r for r in lines if r["project_id"] == project["id"] and r["kind"] in kinds]
        parts.extend(_line(row, config) for row in chosen[:config.render["project_items_per_section"]])
    return "".join(parts)


def render_preferences(lines, config: Config) -> str:
    """
    只渲染显式 global 的有效偏好，不跨项目总结。

    @param lines 当前有效事实。
    @param config 展示时区。
    @return 完整全局偏好视图。
    """
    return "# 全局偏好\n\n" + "".join(_line(r, config) for r in lines if r["project_id"] == 1 and r["kind"] == "preference")


def render_l0(lines, projects: dict, config: Config, now: int) -> str:
    """
    只渲染固定提示和最多五个简短项目名，整个文件最多 256 UTF-8 字节。

    @param lines 当前有效事实。
    @param projects 可见项目按内部 ID 建的映射。
    @param config 雷达天数及项目上限。
    @param now 当前 UTC 毫秒。
    @return 不含事实正文和动态指令的极简雷达。
    """
    cutoff = now - config.render["radar_days"] * DAY_MS
    count = Counter()
    latest = {}
    for row in lines:
        pid = row["project_id"]
        if pid != 1 and cutoff <= row["occurred_at"] <= now:
            count[pid] += 1
            latest[pid] = max(latest.get(pid, 0), row["occurred_at"])
    keys = sorted(count, key=lambda key: (-count[key], -latest[key], projects[key]["project_key"]))
    names = []
    for pid in keys[:config.render["radar_projects"]]:
        candidate = re.sub(r"<[^>]*>", "", projects[pid]["name"])
        candidate = "".join(ch for ch in candidate if ch.isalnum() or ch in " -_")
        names.append(clip_bytes(" ".join(candidate.split()), 21) or projects[pid]["project_key"][:10])
    while names:
        content = L0_FIXED + f"近{config.render['radar_days']}天：" + "、".join(names) + "\n"
        if conservative_units(content) <= L0_BUDGET:
            return content
        names.pop()
    return L0_FIXED


def prune_managed_views(config: Config, wanted: set[str]) -> int:
    """
    清除固定规则下失效的派生文件，不递归删除目录或跟随符号链接。

    @param config 运行目录配置。
    @param wanted 当前必须保留的相对视图路径。
    @return 清除的文件数。
    @throws OSError 文件不能安全删除。
    """
    daily = managed_path(config.home, "views/daily")
    projects = managed_path(config.home, "views/projects")
    candidates = [p for p in daily.iterdir() if DAY_FILE.fullmatch(p.name)]
    candidates.extend(d / "INDEX.md" for d in projects.iterdir()
                      if PROJECT_KEY.fullmatch(d.name) and not d.is_symlink() and d.is_dir())
    count = 0
    for path in candidates:
        if path.relative_to(config.home).as_posix() not in wanted and not path.is_symlink() and path.is_file():
            path.unlink()
            count += 1
    return count


def render_all(con, config: Config, now: int) -> dict:
    """
    逐文件同步视图并在全部成功后对账 revision；单文件失败保留此前内容。

    @param con 命令写锁保护下的独立记忆库连接。
    @param config 渲染及作用域配置。
    @param now 一次渲染使用的统一 UTC 毫秒。
    @return 写入、未变、更早派生文件删除数、revision 及 L0 单位。
    @throws EmemError 文件系统失败，数据库事实不回滚。
    """
    with transaction(con):
        expire_facts(con, now)
    revision, rendered = con.execute("SELECT revision,rendered FROM view_state WHERE id=1").fetchone()
    projects = {p["id"]: p for p in enabled_projects(con, config)}
    params = {"now": now, "projects": canonical_json(list(projects))}
    rows = con.execute(f"""
        SELECT f.*,({VALID}) AS visible_now FROM facts f WHERE f.project_id IN (SELECT value FROM json_each(:projects))
        AND (({VALID}) OR f.status='superseded') ORDER BY f.occurred_at DESC,f.public_id
        """, params).fetchall()
    visible = [r for r in rows if r["visible_now"]]
    output = render_daily(rows, projects, config)
    active = {r["project_id"] for r in visible}
    for pid in sorted(active - {1}):
        project = projects[pid]
        if PROJECT_KEY.fullmatch(project["project_key"]):
            output[f"views/projects/{project['project_key']}/INDEX.md"] = render_project(project, visible, config)
    output["views/global/preferences.md"] = render_preferences(visible, config)
    l0 = render_l0(visible, projects, config, now)
    output["rules/L0.md"] = l0
    written = unchanged = 0
    try:
        for name, text in sorted(output.items()):
            target = managed_path(config.home, name)
            target.parent.mkdir(mode=0o700, exist_ok=True)
            data = text.encode()
            if target.is_file() and target.read_bytes() == data:
                unchanged += 1
            else:
                atomic_write(target, data)
                written += 1
        removed = prune_managed_views(config, set(output))
    except (OSError, EmemError):
        # 同一个修订也可能因到期或日期变化需要重建。
        with transaction(con):
            con.execute("UPDATE view_state SET rendered=-1 WHERE id=1 AND rendered=revision")
        raise EmemError("E_RENDER", render={"written": written, "unchanged": unchanged, "revision": revision,
                                             "rendered_revision": rendered if rendered != revision else -1}) from None
    with transaction(con):
        con.execute("UPDATE view_state SET rendered=? WHERE id=1", (revision,))
    return {"written": written, "unchanged": unchanged, "removed": removed, "revision": revision,
            "rendered_revision": revision, "l0_units": conservative_units(l0)}
