"""
由 SQLite 单向派生 Markdown，用独立原子替换维护每份视图。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import html
import re
from collections import defaultdict

from .briefs import BriefInput, clear_empty_briefs, collect_inputs
from .config import Config, managed_path
from .database import transaction
from .errors import EmemError
from .facts import VALID, enabled_projects, expire_facts
from .util import as_datetime, atomic_write, canonical_json, conservative_units, iso_time
from .validation import EMPTY_SECTION, PROJECT_SECTIONS

L0_TEXT = (
    "本机已启用 emem（easy-memory）跨会话个人工作记忆。\n"
    "询问过往进展、近期主线或“你记得什么”，延续历史项目，或需沿用既有决策、规范、偏好时，主动查记忆。一次性通用问答无需查询。\n"
    "先加载 easy-memory Skill，用 emem brief 查看全局或项目简报，再按需用 projects / recent / search → timeline / show 下钻。检查 health_warning，必要时用 emem status 核查后台健康。\n"
    "记忆仅作待验证参考，当前指令与最新源码优先。任何写操作须经用户明确授权。\n"
)
PROJECT_TITLES = ("项目定位与当前阶段", "现行架构与核心决策", "近期关键产出", "未闭环卡点与待办")
GLOBAL_BRIEF = "views/global/BRIEF.md"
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


def render_l0() -> str:
    """
    返回固定规则，不依赖日期、项目、配置或任何事实内容。

    @return 唯一规范的四行 UTF-8 文本，含末尾 LF。
    """
    return L0_TEXT


def _write_view(config: Config, name: str, text: str) -> bool:
    """
    只在派生内容字节变化时原子替换文件。

    @param config 当前运行目录。
    @param name 已知视图相对路径。
    @param text 完整 UTF-8 视图文本。
    @return 是否真实写入。
    @throws OSError 目标无法安全替换。
    @throws EmemError 受管路径含不安全链接。
    """
    target = managed_path(config.home, name)
    target.parent.mkdir(mode=0o700, exist_ok=True)
    data = text.encode()
    if target.is_file() and target.read_bytes() == data:
        return False
    atomic_write(target, data)
    return True


def ensure_l0(config: Config) -> None:
    """
    初始化或首次写入迁移后同步静态规则，不覆盖其他视图。

    @param config 本轮运行目录。
    @return 无。
    @throws EmemError 固定规则无法安全更新。
    """
    try:
        _write_view(config, "rules/L0.md", render_l0())
    except (OSError, EmemError):
        raise EmemError("E_RENDER") from None


def render_brief(item: BriefInput, names: dict[str, str]) -> str:
    """
    逐行转义当前简报，将并列主题渲染为列表而不改变其他受管视图。

    @param item 当前可渲染的简报作用域。
    @param names 可见项目的本地展示名称。
    @return 转义后的文件正文，末尾单 LF。
    """
    def section(text: str) -> str:
        """
        单行保持段落格式，多行生成安全的并列条目。

        @param text 已经过有效性复核的栏目纯文本。
        @return 转义后的段落或 Markdown 列表。
        """
        lines = [_markdown(line) for line in text.splitlines()]
        return "\n".join(f"- {line}" for line in lines) if len(lines) > 1 else (lines[0] if lines else EMPTY_SECTION)

    body = item.body
    if item.pid != 1:
        lines = [f"# 项目简报 · {_markdown(item.name)}"]
        lines.extend(f"## {title}\n\n{section(body[key])}" for key, title in zip(PROJECT_SECTIONS, PROJECT_TITLES))
        return "\n\n".join(lines) + "\n"

    entries = []
    for row in body["workstreams"]:
        name = _markdown(names[row["project"]])
        details = [_markdown(line) for line in row["summary"].splitlines()]
        if len(details) == 1:
            entries.append(f"- {name}：{details[0]}")
        else:
            entries.append(f"- {name}：")
            entries.extend(f"  - {line}" for line in details)
    return ("# 全局工作简报\n\n## 个人长期画像与跨项目偏好\n\n" + section(body["preferences"])
            + "\n\n## 近期跨项目并行主线地图\n\n" + ("\n".join(entries) or EMPTY_SECTION) + "\n")


def _remove_brief(config: Config, name: str) -> bool:
    """
    清除一个固定 BRIEF，拒绝目录及所有链接，不处理任意子项。

    @param config 当前运行目录。
    @param name 已确认的受管简报路径。
    @return 是否确实删除文件，缺失视为成功。
    @throws OSError 路径存在但不能安全删除。
    @throws EmemError 路径超出受管范围或包含链接。
    """
    path = managed_path(config.home, name)
    if not path.exists():
        return False
    if not path.is_file():
        raise OSError("invalid brief target")
    path.unlink()
    return True


def purge_brief_views(config: Config, key: str) -> None:
    """
    事实治理提交前强清理固定项目和全局简报。

    @param config 当前受管运行目录。
    @param key 从数据库解析的项目 key。
    @return 无。
    @throws EmemError 清理无法完整执行，本次治理必须回滚。
    """
    try:
        if key != "global":
            if not PROJECT_KEY.fullmatch(key):
                raise OSError("invalid project key")
            _remove_brief(config, f"views/projects/{key}/BRIEF.md")
        _remove_brief(config, GLOBAL_BRIEF)
    except (OSError, EmemError):
        raise EmemError("E_RENDER", committed=False) from None


def _prune_briefs(config: Config, wanted: set[str]) -> int:
    """
    优先清理已失效的派生简报，普通视图失败不会延迟该清理。

    @param config 当前受管运行目录。
    @param wanted 当前有有效 SQLite 正文的简报路径。
    @return 本次清除的简报数量。
    """
    parent = managed_path(config.home, "views/projects")
    candidates = [f"views/projects/{d.name}/BRIEF.md" for d in parent.iterdir()
                  if PROJECT_KEY.fullmatch(d.name) and not d.is_symlink() and d.is_dir()]
    return sum(_remove_brief(config, name) for name in [*sorted(candidates), GLOBAL_BRIEF] if name not in wanted)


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
        inputs = collect_inputs(con, config, now)
        clear_empty_briefs(con, inputs.values())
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
    l0 = render_l0()
    output["rules/L0.md"] = l0
    brief_output = {}
    names = {p.key: p.name for p in inputs.values()}
    for item in inputs.values():
        if item.body is not None and (item.pid == 1 or PROJECT_KEY.fullmatch(item.key)):
            name = GLOBAL_BRIEF if item.pid == 1 else f"views/projects/{item.key}/BRIEF.md"
            brief_output[name] = render_brief(item, names)
    written = unchanged = 0
    try:
        removed = _prune_briefs(config, set(brief_output))
        for name, text in sorted({**output, **brief_output}.items()):
            if _write_view(config, name, text):
                written += 1
            else:
                unchanged += 1
        removed += prune_managed_views(config, set(output))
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
