"""
命令行入口、读写边界和同步阶段的恢复契约。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import argparse
import os
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from . import __version__
from .briefs import active_projects, collect_inputs, public_brief
from .budget import BudgetManager
from .compact import compact, fit_report
from .config import Config, init_home, load_config, managed_path, project_ignored, resolve_home
from .database import connect_read, connect_write, transaction
from .diagnostics import (HEARTBEAT_FILE, compact_sync_error, distill_sync_error, doctor, health_snapshot,
                          read_heartbeat_snapshot, record_heartbeat, status)
from .distill import distill
from .errors import EmemError
from .facts import add_fact, correct_fact, enabled_projects, forget_fact, register_project
from .launchd import install_launchd
from .locking import writer_lock
from .models import Kind, ProjectRef
from .render import ensure_l0, purge_brief_views, render_all
from .scan import scan
from .schema import SCHEMA_VERSION, schema_version
from .search import _explicit_cwd_project, list_projects, recent, resolve_project, search, show, timeline
from .sources.t3_reader import local_filesystem
from .sources.t3_sqlite import is_local_project
from .util import atomic_write, canonical_json, iso_time, now_ms, parse_time

READ_COMMANDS = {"brief", "projects", "recent", "search", "timeline", "show", "status", "budget", "doctor"}


class CommandParser(argparse.ArgumentParser):

    """
    将解析错误统一为安全诊断，不回显可能包含私密内容的参数。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def __init__(self, *args, **kwargs):
        """
        禁止主命令及子命令通过缩写触发任意长选项。

        @param args argparse 构造位置参数。
        @param kwargs argparse 构造关键字参数。
        @return 无。
        """
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:
        """
        忽略含未经清洗参数的解析器原始消息。

        @param message argparse 的原始错误文本。
        @return 无。
        @throws EmemError 参数不符合命令约定。
        """
        raise EmemError("E_USAGE")


def _integer(low: int, high: int) -> Callable[[str], int]:
    """
    为 CLI 数量参数绑定明确的上下界。

    @param low 含下限。
    @param high 含上限。
    @return 解析并验证参数的函数。
    """
    def parse(value: str) -> int:
        """
        拒绝非整数和超出范围的数量。

        @param value 命令行文本。
        @return 输入范围内的整数。
        @throws argparse.ArgumentTypeError 参数不是所需整数。
        """
        try:
            number = int(value)
            if low <= number <= high:
                return number
        except ValueError:
            pass
        raise argparse.ArgumentTypeError(f"需要 {low} 至 {high} 的整数")

    return parse


def build_parser() -> argparse.ArgumentParser:
    """
    构建统一放在子命令前的公共选项及全部子命令契约。

    @return 无文件系统副作用的解析器。
    """
    parser = CommandParser(prog="emem", description="本机个人工作记忆；默认不调用外部模型。")
    parser.add_argument("--home", metavar="DIR", help="记忆运行根目录")
    parser.add_argument("--json", action="store_true", help="以单个 UTF-8 JSON 文档输出")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="初始化配置、记忆库及初始视图")
    scan_parser = commands.add_parser("scan", help="从本机来源增量采集")
    scan_parser.add_argument("--dry-run", action="store_true")
    distill_parser = commands.add_parser("distill", help="从复核后的证据蒸馏事实")
    distill_parser.add_argument("--dry-run", action="store_true")
    distill_parser.add_argument("--limit", type=_integer(1, 1000), default=20, metavar="N")
    compact_parser = commands.add_parser("compact", help="整理有效事实并更新工作简报")
    compact_parser.add_argument("--dry-run", action="store_true")
    compact_parser.add_argument("--force", action="store_true")
    commands.add_parser("render", help="从 SQLite 重建受管 Markdown")
    sync_parser = commands.add_parser("sync", help="依次采集、蒸馏、整理及重建视图")
    sync_parser.add_argument("--limit", type=_integer(1, 1000), default=20, metavar="N")
    brief_parser = commands.add_parser("brief", help="只读查看全局或项目工作简报")
    for scoped in (compact_parser, brief_parser):
        selection = scoped.add_mutually_exclusive_group()
        selection.add_argument("--project", metavar="KEY")
        selection.add_argument("--cwd", metavar="DIR")
        selection.add_argument("--global", dest="global_scope", action="store_true")

    projects = commands.add_parser("projects", help="按近期有效事实列出项目总览")
    projects.add_argument("--since", metavar="TIME")
    projects.add_argument("--limit", type=_integer(1, sys.maxsize), default=20, metavar="N")
    projects.add_argument("--all", action="store_true", help="同时列出范围内没有有效事实的已登记项目")
    latest = commands.add_parser("recent", help="浏览最近的有效事实，无需关键词")
    latest.add_argument("-k", "--limit", type=_integer(1, 20), default=10, metavar="N")
    query = commands.add_parser("search", help="按文字、实体、项目及时间检索")
    query.add_argument("query", metavar="QUERY")
    query.add_argument("-k", dest="limit", type=_integer(1, 20), default=3, metavar="N")
    for reader in (latest, query):
        scope = reader.add_mutually_exclusive_group()
        scope.add_argument("--project", metavar="KEY")
        scope.add_argument("--cwd", metavar="DIR")
        reader.add_argument("--kind", type=Kind, choices=tuple(Kind))
        reader.add_argument("--since", metavar="TIME")
    near = commands.add_parser("timeline", help="查看同项目同日的相邻事实")
    near.add_argument("public_id", metavar="PUBLIC_ID")
    near.add_argument("--around", type=_integer(0, 10), default=2, metavar="N")
    detail = commands.add_parser("show", help="查看完整事实、版本和证据定位")
    detail.add_argument("public_id", metavar="PUBLIC_ID")
    detail.add_argument("--evidence-page", type=_integer(1, sys.maxsize), default=1, metavar="N")

    add = commands.add_parser("add", help="人工补录一条事实")
    add.add_argument("text", metavar="TEXT")
    add.add_argument("--kind", type=Kind, choices=tuple(Kind), default=Kind.NOTE)
    add.add_argument("--expires-at", metavar="TIME")
    scope = add.add_mutually_exclusive_group()
    scope.add_argument("--project", metavar="KEY")
    scope.add_argument("--cwd", metavar="DIR")
    scope.add_argument("--global", dest="global_scope", action="store_true")
    correct = commands.add_parser("correct", help="关闭旧事实并创建人工后继版本")
    correct.add_argument("public_id", metavar="PUBLIC_ID")
    correct.add_argument("text", metavar="TEXT")
    correct.add_argument("--kind", type=Kind, choices=tuple(Kind))
    correct.add_argument("--expires-at", metavar="TIME")
    forget = commands.add_parser("forget", help="忘记整条事实版本链并清理视图")
    forget.add_argument("public_id", metavar="PUBLIC_ID")
    commands.add_parser("status", help="查看队列、同步心跳、调度及视图状态")
    commands.add_parser("budget", help="查看日月预算、预占、未知计费及熔断")
    reset = commands.add_parser("reset-circuit", help="解除模型熔断并清除阶段降级冷却")
    reset.add_argument("--stage", choices=("distill", "compact"), help="只重置指定阶段；默认重置两阶段")
    commands.add_parser("doctor", help="只读诊断本机能力和当前配置")
    launchd = commands.add_parser("install-launchd", help="预览或显式写入 LaunchAgent；不装载")
    launchd.add_argument("--apply", action="store_true")
    return parser


def _initialize(home: Path, now: int) -> dict:
    """
    初始化或补齐受管目录，保留既有 TOML 并同步固定 L0。

    @param home 规范化的运行根。
    @param now 初始化 UTC 毫秒。
    @return 路径、schema 版本及创建标志。
    @throws EmemError 无法初始化或已有数据库版本不受支持。
    """
    previous = os.umask(0o077)
    try:
        managed_path(home, "run").mkdir(parents=True, exist_ok=True)
        with writer_lock(home):
            config_created = init_home(home)
            config = load_config(home)
            db_created = not config.db.exists()
            with closing(connect_write(config.db, initialize=True)) as con:
                if config_created or db_created or not managed_path(home, "views/global/preferences.md").is_file():
                    render_all(con, config, now)
                else:
                    ensure_l0(config)
        created = config_created or db_created
        return {"home": str(home), "schema_version": SCHEMA_VERSION, "created": created, "existing": not created}
    finally:
        os.umask(previous)


def _add_project(con, config: Config, args: argparse.Namespace):
    """
    选择人工补录作用域，允许在真实存在的本机目录先行登记项目。

    @param con 当前事实写事务，失败时同时撤销新登记。
    @param config 当前黑名单与受管目录。
    @param args 已验证的互斥作用域参数。
    @return 数据库中选中的项目行。
    @throws EmemError 作用域不存在、歧义、非本机或被排除。
    """
    projects = enabled_projects(con, config)
    if args.global_scope or args.project is not None:
        return resolve_project(projects, key="global" if args.global_scope else args.project)
    try:
        cwd = Path(args.cwd).expanduser().resolve(strict=True) if args.cwd is not None else Path.cwd().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise EmemError("E_NOT_FOUND") from None
    if not cwd.is_dir() or cwd == cwd.parent or cwd.is_relative_to(config.home):
        raise EmemError("E_NOT_FOUND")

    by_id = {p["id"]: p for p in projects}
    chosen = _explicit_cwd_project(con, cwd, by_id.keys(), required=False)
    if chosen is not None:
        if not local_filesystem(cwd):
            raise EmemError("E_NOT_FOUND")
        return by_id[chosen]

    if is_local_project(str(cwd), config.source["local_roots"]) is None or project_ignored(
            config.source["ignore_projects"], str(cwd), cwd.name, cwd):
        raise EmemError("E_NOT_FOUND")
    project = register_project(con, ProjectRef("manual", str(cwd), cwd.name, cwd), config=config)
    return con.execute("SELECT * FROM projects WHERE id=?", (project,)).fetchone()


def _select_scope(con, config: Config, args: argparse.Namespace) -> int | None:
    """
    在同一命令快照中解析简报作用域，显式目录不回退隐藏项目。

    @param con 已打开的命令数据库连接。
    @param config 当前项目可见性配置。
    @param args 已校验的互斥简报作用域。
    @return 显式作用域 ID；未指定时为 None。
    @throws EmemError 指定项目不存在、不可见或有歧义。
    """
    if args.project is None and args.cwd is None and not args.global_scope:
        return None
    projects = enabled_projects(con, config)
    if args.cwd is not None:
        return _explicit_cwd_project(con, args.cwd, {p["id"] for p in projects})
    return resolve_project(projects, key="global" if args.global_scope else args.project)["id"]


def sync(con, config: Config, now: int, *, limit: int = 20) -> dict:
    """
    在同一次命令锁内串行采集、蒸馏、整理和渲染，最后记录心跳。

    @param con 单写者保护下的独立库连接。
    @param config 同一轮使用的配置。
    @param now 采集观察的 UTC 毫秒。
    @param limit 最多处理的蒸馏任务数。
    @return 各阶段结果及是否降级。
    @throws EmemError 已知阶段失败时携带最终阶段摘要及首个硬错误。
    """
    stages = {}
    failures = []
    last_progress = heartbeat_error = None
    throttle = min(30_000, config.schedule["interval_seconds"] * 500)

    def progress(*, force: bool = False, scan_at: int | None = None) -> None:
        """
        只在真实推进点刷新心跳，文件写失败不打断已提交的业务阶段。

        @param force 阶段边界是否跳过节流。
        @param scan_at 本轮已成功的采集观察时间。
        @return 无。
        """
        nonlocal last_progress, heartbeat_error
        current = now_ms()
        if not force and last_progress is not None and current - last_progress < throttle:
            return
        last_progress = current
        try:
            record_heartbeat(config, scan_at=scan_at, progress_at=current)
        except EmemError as exc:
            heartbeat_error = exc.code

    progress(force=True)
    for name, work in (("scan", lambda: scan(con, config, now)),
                       ("distill", lambda: distill(con, config, now_ms(), limit=limit, progress=progress)),
                       ("compact", lambda: compact(con, config, now_ms(), external_allowed="error" not in stages["scan"],
                                                   progress=progress)),
                       ("render", lambda: render_all(con, load_config(config.home), now_ms()))):
        try:
            stages[name] = work()
        except EmemError as exc:
            stages[name] = {**exc.details.get(name, {}), "error": exc.code}
            failures.append(exc.code)
        except (sqlite3.Error, OSError):
            stages[name] = {"error": "E_STORAGE"}
            failures.append("E_STORAGE")
        else:
            if name != "render":
                progress(force=True, scan_at=now if name == "scan" else None)

    sync_at = now_ms()
    if heartbeat_error:
        stages["heartbeat"] = {"error": heartbeat_error}
        failures.append(heartbeat_error)
    reasons = stages["distill"].get("reasons", {})
    compact_reasons = stages["compact"].get("reasons", {})
    sync_error = failures[0] if failures else distill_sync_error(reasons) or compact_sync_error(compact_reasons)
    circuit = BudgetManager(con, config).effective_circuit(sync_at)["open"]
    stages["degraded"] = bool(sync_error or circuit or "circuit_open" in reasons or "circuit_open" in compact_reasons)
    try:
        record_heartbeat(config, scan_at=now if "error" not in stages["scan"] else None, sync_at=sync_at,
                         sync_error=sync_error)
    except EmemError as exc:
        stages["heartbeat"] = {"error": exc.code}
        stages["degraded"] = True
        failures.append(exc.code)
    if failures:
        raise EmemError(failures[0], **stages)
    return stages


def dispatch(args: argparse.Namespace, home: Path, now: int) -> dict | bytes:
    """
    为已校验的命令选择连接模式、命令锁及业务实现。

    @param args 已解析的命令和入口参数。
    @param home 规范化的运行根。
    @param now 本次命令的 UTC 毫秒。
    @return 可序列化结果，或 LaunchAgent 的 XML。
    @throws EmemError 命令失败，细节仅包含安全状态。
    @throws sqlite3.Error 数据库读取、写入或提交失败。
    @throws OSError 受管文件读写或恢复失败。
    """
    name = args.command
    if name == "init":
        return _initialize(home, now)
    config = load_config(home)
    dry = getattr(args, "dry_run", False)
    if name in READ_COMMANDS or dry:
        start = getattr(args, "since", None)
        since = parse_time(start, config.tz, relative_to=now) if start is not None else 0
        with closing(connect_read(config.db)) as con:
            if name == "scan":
                return scan(con, config, now, dry_run=True)
            if name == "distill":
                return distill(con, config, now, limit=args.limit, dry_run=True)
            if name in {"brief", "compact"}:
                con.execute("BEGIN")
                selected = _select_scope(con, config, args)
                if name == "compact":
                    return compact(con, config, now, selected=selected, dry_run=True, force=args.force)
                inputs = collect_inputs(con, config, now)
                health = health_snapshot(con, config, now)
                return public_brief(inputs.get(selected or 1), active_projects(inputs), config,
                                    entries=selected is None, warning=health["health_warning"],
                                    model_fallbacks=health["model_fallbacks"], migration_required=schema_version(con) == 1)
            if name == "projects":
                return list_projects(con, config, now, since=since, limit=args.limit, include_empty=args.all)
            if name in {"search", "recent"}:
                filters = {"project": args.project, "cwd": args.cwd, "kind": args.kind, "since": since, "limit": args.limit}
                if name == "recent":
                    return recent(con, config, now, **filters)
                return search(con, config, args.query, now, **filters)
            if name == "timeline":
                return timeline(con, config, args.public_id, now, around=args.around)
            if name == "show":
                con.execute("BEGIN")
                return show(con, config, args.public_id, now, evidence_page=args.evidence_page)
            if name == "status":
                con.execute("BEGIN")
                return status(con, config, now)
            if name == "doctor":
                return doctor(con, config, now)
            return BudgetManager(con, config).summarize(now)
    if name == "install-launchd":
        return install_launchd(config, apply=args.apply)
    expires = getattr(args, "expires_at", None)
    expiry = parse_time(expires, config.tz) if expires is not None else None
    if not config.db.is_file():
        raise EmemError("E_NOT_INITIALIZED")
    with writer_lock(home), closing(connect_write(config.db, on_migrate=lambda: ensure_l0(config),
                                                   upgrade=name != "reset-circuit")) as con:
        if name == "reset-circuit":
            provider = config.distill["provider"]
            stages = [args.stage] if args.stage is not None else ["distill", "compact"]
            reset_models = []
            if provider != "rule_only":
                models = config.models
                reset_models = sorted({
                    model for stage in stages for slot, model in models[stage].items()
                    if model or (provider == "qoder_cli" and slot == "primary")
                })
            previous, marker = read_heartbeat_snapshot(config, strict=True)
            cleared = 0
            heartbeat_written = False
            try:
                with transaction(con):
                    if schema_version(con) >= 3:
                        cleared = con.executemany("DELETE FROM model_fallbacks WHERE stage=?",
                                                  ((stage,) for stage in stages)).rowcount
                    reset_at = now_ms()
                    record_heartbeat(config, circuit_reset_at={f"{provider}:{model}": reset_at for model in reset_models},
                                     clear_sync_error=True, marker=marker)
                    heartbeat_written = True
            except sqlite3.Error:
                if heartbeat_written:
                    path = managed_path(home, HEARTBEAT_FILE)
                    if previous is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_write(path, previous)
                raise
            return {"provider": provider, "stages": stages, "reset_models": reset_models,
                    "cleared_fallbacks": cleared, "reset_at": iso_time(reset_at, config.tz)}
        if name == "sync":
            return sync(con, config, now, limit=args.limit)
        if name == "scan":
            result = scan(con, config, now)
            record_heartbeat(config, scan_at=now)
            return result
        if name == "distill":
            return distill(con, config, now, limit=args.limit)
        if name == "compact":
            selected = _select_scope(con, config, args)
            report = compact(con, config, now, selected=selected, force=args.force)
            try:
                report["render"] = render_all(con, load_config(home), now_ms())
            except EmemError as exc:
                raise EmemError(exc.code, compact=report, **exc.details) from None
            return fit_report(report)
        if name == "render":
            return render_all(con, config, now)
        with transaction(con):
            if name == "add":
                return add_fact(con, config, _add_project(con, config, args), args.kind, args.text, now, expiry)
            if name == "correct":
                result = correct_fact(con, config, args.public_id, args.text, now, kind=args.kind, expiry=expiry)
            else:
                result = forget_fact(con, args.public_id, now)
            key = con.execute("""
                SELECT p.project_key FROM facts f JOIN projects p ON p.id=f.project_id WHERE f.public_id=?
                """, (args.public_id,)).fetchone()[0]
            purge_brief_views(config, key)
        try:
            render_all(con, config, now)
        except EmemError as exc:
            raise EmemError(exc.code, **exc.details, **result, committed=True, rendered=False) from None
        return {**result, "rendered": True}


def emit_result(result: dict | bytes, *, as_json: bool, error: bool = False, command: str | None = None) -> None:
    """
    写出一个 UTF-8 文档；非 JSON 模式下保留 plist 预览和熔断重置文本。

    @param result 安全的结果对象或内部生成的 plist 字节。
    @param as_json 是否要求机器可读的 JSON 输出。
    @param error 错误写 stderr，其余写 stdout。
    @param command 成功结果对应的子命令名。
    @return 无。
    @throws OSError 无法写入结果管道。
    """
    stream = sys.stderr if error else sys.stdout
    if isinstance(result, bytes):
        content = (canonical_json({"plist": result.decode()}) + "\n").encode() if as_json else result
    elif error and not as_json:
        detail = result["error"]
        stages = {k: v for k, v in result.items() if k not in {"ok", "error"}}
        diagnostic = "\n" + canonical_json(stages) if stages else ""
        content = f"{detail['code']}: {detail['message']}{diagnostic}\n".encode()
    elif command == "reset-circuit" and not as_json:
        stages = "、".join(result["stages"])
        content = (f"已重置 {result['provider']} 的熔断（{stages}，共 {len(result['reset_models'])} 个模型），"
                   f"清除 {result['cleared_fallbacks']} 条降级冷却记录。时间：{result['reset_at']}\n").encode()
    else:
        content = (canonical_json(result) + "\n").encode()
    if hasattr(stream, "buffer"):
        stream.buffer.write(content)
    else:
        stream.write(content.decode())


def main(argv: list[str] | None = None) -> int:
    """
    运行独立 CLI，对外只输出稳定错误而不回显底层来源或 Provider 内容。

    @param argv 不含程序名的参数，None 使用进程参数。
    @return 契约定义的进程退出码。
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = build_parser().parse_args(argv)
        emit_result(dispatch(args, resolve_home(args.home), now_ms()), as_json=args.json, command=args.command)
        return 0
    except EmemError as exc:
        error = exc
    except (sqlite3.Error, OSError):
        error = EmemError("E_STORAGE")
    except (Exception, KeyboardInterrupt):
        error = EmemError("E_INTERNAL")
    emit_result(error.payload(), as_json="--json" in argv, error=True)
    return error.exit_code
