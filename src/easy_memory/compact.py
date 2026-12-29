"""
Stage 2 的整理节奏、匿名输入、预占及原子提交。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from posixpath import normpath
from urllib.parse import urlparse

from .briefs import (
    BriefInput, active_projects, clip_section, collect_inputs, fit_global, local_brief, profile_rows, profile_text,
    project_projection,
)
from .budget import BudgetManager, recover_interrupted_calls
from .config import Config, _case_insensitive, _same_directory, load_config, normalize_project_name
from .database import bump_revision, invalidate_briefs, transaction
from .diagnostics import compact_sync_error
from .distill import _provider_config_reason
from .distillers import make_distiller
from .distillers.base import ProviderError
from .errors import EmemError
from .facts import apply_retirements, enabled_projects, expire_facts
from .models import CompactFact, CompactPacket, CompactProject, CompactResult, Kind, ProjectRef, Usage, recency_key
from .preprocess import (
    ABS_REFERENCE, CJK_PUNCTUATION, PERSONAL, _balanced_reference_end, _iter_url_spans, classify_sensitivity, extract_compact_paths,
    sanitize_text, without_compact_urls,
)
from .scan import prepare_snapshot
from .schema import schema_version
from .sources import SOURCES
from .sources.t3_sqlite import is_local_project
from .util import canonical_json, conservative_units, digest, now_ms
from .validation import EMPTY_SECTION, PROJECT_SECTIONS, local_path, statement_key, summary_sentences, validate_compact_result

RESPONSE_BYTES = 16000
FORMAL = {"count", "interval", "force", "project_refresh"}
FACT_ID = re.compile(r"(?<![A-Za-z0-9_])f_[0-9a-f]{32}(?![A-Za-z0-9_])")
SOURCE_ID_RUN = re.compile(r"[A-Za-z0-9_.:-]+")
SOURCE_ID_SEPARATOR = re.compile(r"[.:]")
ASCII_ID_START = r"(?<![A-Za-z0-9_-])"
ASCII_ID_END = r"(?![A-Za-z0-9_-])"
ROOT_SPELLING = re.compile(r"/++")
ROOT_CHAR = re.compile(rf"""[^\s{CJK_PUNCTUATION}`"'<>{{}}]""")
ROOT_VARIANT = re.compile(r"/(?:/|\.\.?(?:/|\Z))")


@dataclass(frozen=True, slots=True)
class RequestPlan:

    """
    当前作用域可安全发送的实际完整输入及其来源复核目标。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    packet: CompactPacket

    units: int = 0

    limited: bool = False

    reason: str | None = None

    sessions: tuple = ()

    @property
    def key(self) -> str:
        """
        固定相同输入的重放键，不随新旧排序优先级或时间变化。

        @return 本轮实际发送内容的摘要。
        """
        return digest(["compact-v1", self.packet.scope, self.packet.project,
                       sorted((f.id, f.digest) for f in self.packet.facts),
                       sorted((p.key, digest([p.sections, p.latest_at])) for p in self.packet.projects)])


def _root_patterns(root: str, home: Path) -> set[str]:
    """
    保护登记根、解析后的根、同目录系统别名和清洗后仍可定位的 Home 别名。

    @param root 已登记的项目根，历史目录可能已不存在。
    @param home 清洗时使用的受管 Home。
    @return 独立正则分支；仅确认卷的大小写语义后忽略大小写。
    """
    directory = Path(root)
    spellings = {root, directory.as_posix(), normpath(root)}
    try:
        resolved = directory.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        resolved = None

    if resolved is not None:
        spellings.add(resolved.as_posix())
        if len(resolved.parts) > 2 and resolved.parts[1].casefold() == "private":
            alias = Path(resolved.anchor, *resolved.parts[2:])
            if _same_directory(resolved, alias):
                spellings.add(alias.as_posix())

    for spelling in tuple(spellings):
        spellings.add(PERSONAL.sub("~", spelling))
        for prefix in (str(home), str(Path.home())):
            if spelling.startswith(prefix + "/"):
                spellings.add("~" + spelling[len(prefix):])
    spellings.discard("~")
    patterns = set(map(re.escape, spellings))
    return {f"(?i:{pattern})" for pattern in patterns} if resolved and _case_insensitive(resolved, resolved) else patterns


def _identity_pattern(con, proofs: Iterable[sqlite3.Row], config: Config) -> re.Pattern[str]:
    """
    对实时不可见项目保护展示名，对所有登记项目及证据维持身份和根路径防线。

    @param con 当前记忆库连接；登记根包括不可见和已排除的项目。
    @param proofs 本包事实关联的全部证据行。
    @param config 本轮已验证的根目录与实时排除规则。
    @return 匿名检查器；可见展示名只在明确命名语境中拦截。
    """
    visible_ids = {p["id"] for p in enabled_projects(con, config)}
    shown, protected, values, roots = set(), set(), set(), set()
    for pid, name, external_id, root in con.execute("SELECT id,name,external_id,root FROM projects WHERE id<>1"):
        if name:
            visible = pid in visible_ids and bool(root) and is_local_project(root, config.source["local_roots"]) == Path(root)
            (shown if visible else protected).add(name)
        if external_id:
            values.add(external_id)
        if root:
            roots.add(root)

    for pattern in config.source["ignore_projects"]:
        mode, sep, value = pattern.partition(":")
        if sep and mode == "id" and value:
            values.add(value)
        if not sep or mode == "name" and value:
            label = value if sep else pattern
            protected.update((label, normalize_project_name(label)))
    protected.discard("")
    values.update(row[key] for row in proofs for key in ("thread_id", "run_id", "message_id") if row[key])

    # 四字节字符被截断时，登记展示名的 ASCII 前缀至少保留 253B。
    prefixes = {name for name in protected if name.isascii() and len(name) >= 253}
    values.update(protected - prefixes)
    groups = [FACT_ID.pattern]
    ascii_ids = sorted(re.escape(value) for value in values if value.isascii())
    if ascii_ids:
        groups.append(ASCII_ID_START + "(?:" + "|".join(ascii_ids) + ")" + ASCII_ID_END)
    if prefixes:
        groups.append(ASCII_ID_START + "(?:" + "|".join(map(re.escape, sorted(prefixes))) + ")")
    groups.extend(map(re.escape, sorted(value for value in values if not value.isascii())))
    groups.extend(sorted({pattern for root in roots for pattern in _root_patterns(root, config.home)}))

    if shown := shown - protected:
        named = "(?:" + "|".join(re.escape(name) + (ASCII_ID_END if name[-1].isascii() else "") for name in sorted(shown)) + ")"
        labels = "(?:" + "|".join((ASCII_ID_START if name[0].isascii() else "") + re.escape(name) for name in sorted(shown)) + ")"
        opening = r"\s*[\"'“‘「『【《`]?\s*"
        closing = r"\s*[\"'”’」』】》`]?\s*"
        verb = r"(?:叫(?:做)?|是|为)"
        naming = rf"(?:项目\s*(?:的\s*)?名(?:称|字)?\s*{verb}?|项目\s*{verb})\s*[:：]?"
        groups.extend((naming + opening + named,
                       rf"名(?:称|字)?\s*{verb}" + opening + named + closing + r"的\s*项目",
                       labels + closing + "项目"))
    return re.compile("|".join(groups))


def _source_fragments(text: str) -> Iterator[str]:
    """
    保留点和冒号构成的完整 ID，也枚举以这两种标点为边界的子串。

    @param text 实际待发送文本，可含中文与相邻标点。
    @return 可在来源库中精确查找的 ASCII 片段，不截断连字符和下划线。
    """
    for match in SOURCE_ID_RUN.finditer(text):
        token = match[0]
        separators = [m.start() for m in SOURCE_ID_SEPARATOR.finditer(token)]
        ends = (*separators, len(token))
        for start in (0, *(i + 1 for i in separators)):
            yield from (token[start:end] for end in ends if end > start)


def _source_identity_hits(con, texts: set[str]) -> set[str]:
    """
    按候选正文批量查全库来源身份，不为每条事实重复扫描历史表。

    @param con 当前记忆库连接；黑名单与项目作用域不限制查询。
    @param texts 同一批可能实际发送的正文。
    @return 含任一已登记来源身份、必须留在本地的正文集合。
    """
    if not texts:
        return set()
    by_text = {text: set(_source_fragments(text)) for text in texts}
    candidates = set().union(*by_text.values())
    rows = con.execute("""
        WITH stored(value) AS (
          SELECT thread_id FROM sessions
          UNION ALL SELECT run_id FROM source_events
          UNION ALL SELECT message_id FROM source_events
        )
        SELECT DISTINCT value FROM stored
        WHERE value IN (SELECT value FROM json_each(?))
           OR (value<>'' AND value GLOB '*[^A-Za-z0-9_.:-]*' AND instr(?,value)>0)
        """, (canonical_json(sorted(candidates)), "\0".join(texts)))
    matches = {row[0] for row in rows}
    literals = matches - candidates
    return {text for text, fragments in by_text.items()
            if fragments & matches or any(literal in text for literal in literals)}


def _root_references(text: str) -> Iterator[str]:
    """
    收集需做目录身份归一化的本地拼写和网址路径，不按网址主机解释本地根。

    @param text 待外发的原文或清洗结果。
    @return 保留完整平衡括号的本地拼写及 URL 的路径部分。
    """
    end = 0
    for start in ROOT_SPELLING.finditer(text):
        if start.start() < end:
            continue
        end = _balanced_reference_end(text, start.end(), ROOT_CHAR)
        path = text[start.start():end]
        if ROOT_VARIANT.search(path):
            yield path

    for left, right in _iter_url_spans(text):
        url = text[left:right]
        prefix, scheme_sep, _ = url.partition("://")
        if not url.startswith("//") and (not scheme_sep or "/" in prefix):
            url = "//" + url
        with suppress(ValueError):
            if path := urlparse(url).path:
                yield path


def _outgoing_text(raw: str, config: Config, root: Path | None, identities: re.Pattern[str],
                   allowed_paths: set[str] | None) -> str | None:
    """
    为原子事实、复用正文及缩略投影使用同一套匿名和路径检查。

    @param raw 本轮待出包文本。
    @param config 用于额外屏蔽运行根的配置。
    @param root 项目根；全局作用域用 None。
    @param identities 不可出包的真实标识匹配器。
    @param allowed_paths 本轮证据支持的路径；人工事实正文无需另查支持时为 None。
    @return 安全规范正文，不可外发时为 None。
    """
    text = sanitize_text(raw, home=config.home, project=root)
    if not text.text or text.sensitive:
        return None

    views = (raw,) if text.text == raw else (raw, text.text)
    if any(identities.search(view) for view in views) or ABS_REFERENCE.search(without_compact_urls(text.text)):
        return None
    paths = set().union(*(extract_compact_paths(view) for view in views))
    absolute = {path for path in paths if local_path(path)}

    # POSIX 对恰好两条前导斜杠可能保留原样；此处统一与登记的本机根比较。
    variants = absolute | {path for view in views for path in _root_references(view)}
    normalized = {normpath("/" + path.lstrip("/") if path.startswith("/") else path) for path in variants}
    if absolute or any(map(identities.search, normalized)) or allowed_paths is not None and paths - allowed_paths:
        return None
    return text.text


def _eligible(item: BriefInput, config: Config, identities: re.Pattern[str], unavailable: set[int]) -> list[dict]:
    """
    任一关联不合格即挡住整个事实，不能以另一条干净证据替代。

    @param item 当前作用域的事实及其全部证据状态。
    @param config 用于再次清洗正文的运行设置。
    @param identities 不可出包的真实标识匹配器。
    @param unavailable 已复核失败的内部会话 ID 集。
    @return 静态安全且未被复核拒绝的完整事实。
    """
    raw_root = item.project["root"]
    root = Path(raw_root) if raw_root else None
    if item.pid != 1 and (root is None or is_local_project(raw_root, config.source["local_roots"]) != root):
        return []

    qualified = []
    for fact in item.facts:
        if fact["job_sensitive"]:
            continue
        proofs = item.evidence[fact["id"]]
        if fact["origin"] != "manual" and not any(e["role"] == "user" and e["sid"] is not None for e in proofs):
            continue
        if any(not e["current"] or e["forgotten"] or classify_sensitivity(e["excerpt"]) or e["job_sensitive"]
               or (e["sid"] is None and e["role"] != "manual")
               or (e["sid"] is not None and (e["sid"] in unavailable or e["session_project"] != item.pid
                   or e["state"] not in {"ready", "clean"} or e["session_sensitive"])) for e in proofs):
            continue
        paths = None if fact["origin"] == "manual" else set().union(*(extract_compact_paths(e["excerpt"]) for e in proofs))
        if text := _outgoing_text(fact["body"], config, root, identities, paths):
            qualified.append({**dict(fact), "body": text})
    return qualified


def _pack_facts(pack: CompactPacket, rows, provider, limits) -> tuple[CompactPacket, int]:
    """
    用实际供应商编码为完整事实分配临时编号，不发送部分事实。

    @param pack 已确定作用域及项目栏目输入的包。
    @param rows 按优先顺序选出的合格事实。
    @param provider 用同一序列化路径计算请求大小的适配器。
    @param limits 当前调用的完整输入和输出上限。
    @return 已排入事实的包及实际完整请求字节数。
    """
    size = provider.request_units(pack, limits)
    for f in rows:
        fact = CompactFact(f["id"], f"a{len(pack.facts) + 1}", f["project_id"], Kind(f["kind"]), f["origin"], f["body"],
                           f["digest"], f["occurred_at"], f["recorded_at"])
        extra = replace(pack, facts=(*pack.facts, fact))
        measured = provider.request_units(extra, limits)
        if measured <= limits.max_input_tokens:
            pack, size = extra, measured
    return pack, size


def _build_packet(con, item: BriefInput, projects: list[BriefInput], provider, config: Config,
                  unavailable: set[int]) -> RequestPlan:
    """
    依完整计量构造一次请求；全局超限时只缩栏目，不删合格项目。

    @param con 当前记忆库连接，用于取得不应外发的项目身份。
    @param item 当前整理作用域。
    @param projects 所有当前可见活跃项目。
    @param provider 用同一序列化路径计算实际请求计量的适配器。
    @param config 当前输入与输出上限。
    @param unavailable 已知不能安全复核的会话。
    @return 实际可发送请求或稳定的本地降级原因。
    """
    scopes = {p.pid: p for p in (item, *projects)}
    proofs = (proof for p in scopes.values() for group in p.evidence.values() for proof in group)
    identities = _identity_pattern(con, proofs, config)
    qualified = {pid: _eligible(p, config, identities, unavailable) for pid, p in scopes.items()}
    checked_texts = {f["body"] for facts in qualified.values() for f in facts}
    for p in projects:
        if p.body is not None and qualified[p.pid] and len(qualified[p.pid]) == len(p.facts) and p.stored["mode"] != "provisional":
            checked_texts.update(p.body.values())
    if projects:
        checked_texts.add(EMPTY_SECTION)
    blocked_texts = _source_identity_hits(con, checked_texts)
    qualified = {pid: [f for f in facts if f["body"] not in blocked_texts] for pid, facts in qualified.items()}
    children = [(p, qualified[p.pid]) for p in projects if qualified[p.pid]]
    rows = qualified[item.pid]
    pack = CompactPacket(item.key)
    if not rows and not children:
        return RequestPlan(pack, limited=True, reason="snapshot_changed" if unavailable else "sensitive_evidence")

    if item.pid == 1:
        rows = profile_rows(item, projects, qualified=qualified)
    else:
        new_kinds = {r["kind"] for r in rows if r["id"] in item.new}
        rows.sort(key=lambda r: (0 if r["id"] in item.new else 1 if r["origin"] == "manual" and r["kind"] == "decision"
                                 else 2 if r["kind"] in new_kinds else 3, -r["occurred_at"], -r["id"]))
    limits = config.limits
    pack, size = _pack_facts(pack, rows, provider, limits)
    if rows and not pack.facts:
        return RequestPlan(pack, limited=True, reason="input_limit")

    # 正式正文的路径只由当前合格事实支撑，不能自行给旧引用背书。
    materials = {}
    for p, allowed in children:
        root = Path(p.project["root"])
        paths = set().union(*(extract_compact_paths(f["body"]) for f in allowed))
        full = p.body
        if (full is None or p.stored["mode"] == "provisional" or len(allowed) != len(p.facts)
                or any(full[key] in blocked_texts or _outgoing_text(full[key], config, root, identities, paths) != full[key]
                       for key in PROJECT_SECTIONS)):
            full = None
        materials[p.pid] = (root, paths, full, max(f["occurred_at"] for f in allowed))

    projection_limited = False
    if children:
        children.sort(key=lambda pair: recency_key(materials[pair[0].pid][3], pair[0].key))
        blank = "" if EMPTY_SECTION in blocked_texts or identities.search(EMPTY_SECTION) else EMPTY_SECTION
        for cap in (None, 720, 360, 180, 90, 48):
            inputs, projection_limited = [], False
            for p, allowed in children:
                root, paths, full, latest = materials[p.pid]
                if full is not None and cap is None:
                    body, omitted = full, bool(p.stored["limited"])
                else:
                    if full is None:
                        body, omitted = project_projection(allowed, section_bytes=cap or 720)
                    else:
                        body = {key: clip_section(full[key], cap) for key in PROJECT_SECTIONS}
                        omitted = body != full or bool(p.stored["limited"])
                    for key, text in body.items():
                        if full is not None and text == full[key]:
                            continue
                        safe = _outgoing_text(text, config, root, identities, paths)
                        body[key] = safe or blank
                        omitted |= safe is None
                projection_limited |= omitted
                inputs.append(CompactProject(p.key, tuple(body.items()), latest))

            # 截断可能让原本嵌在更长标识中的来源 ID 变成独立片段。
            pending = {text for p in inputs for _, text in p.sections} - checked_texts
            blocked_texts.update(_source_identity_hits(con, pending))
            checked_texts.update(pending)
            for i, project in enumerate(inputs):
                sections = tuple((key, blank if text in blocked_texts else text) for key, text in project.sections)
                if sections != project.sections:
                    inputs[i] = replace(project, sections=sections)
                    projection_limited = True
            pack = replace(pack, projects=tuple(inputs))
            size = provider.request_units(pack, limits)
            if size <= limits.max_input_tokens:
                break
        else:
            # 先缩栏目，最小投影仍超限才缩减画像；不丢掉任何合格项目。
            pack, size = _pack_facts(replace(pack, facts=()), rows, provider, limits)
            if size > limits.max_input_tokens or rows and not pack.facts:
                return RequestPlan(pack, limited=True, reason="input_limit")

    ids_by_project = defaultdict(set)
    for fact in pack.facts:
        ids_by_project[fact.project_id].add(fact.id)
    for p, allowed in children:
        ids_by_project[p.pid].update(f["id"] for f in allowed)

    sessions = {}
    for pid, ids in ids_by_project.items():
        p = scopes[pid]
        root = Path(p.project["root"]) if p.project["root"] else None
        ref = ProjectRef(p.project["source"], p.project["external_id"], p.name, root)
        for fid in ids:
            for e in p.evidence[fid]:
                if e["sid"] is not None:
                    sessions[e["sid"]] = (e["sid"], ref, e["thread_id"], e["session_digest"])

    limited = projection_limited or len(pack.facts) < len(rows) or len(qualified[item.pid]) < len(item.facts)
    if item.pid == 1:
        limited = limited or any(len(qualified[p.pid]) < len(p.facts) for p in projects)
    return RequestPlan(pack, size, limited, sessions=tuple(sessions[s] for s in sorted(sessions)))


def _unverified(plan: RequestPlan, adapter, config: Config, now: int, verified: set[int]) -> set[int]:
    """
    在事务外按会话去重复核快照与敏感信号。

    @param plan 实际发送输入所依赖的来源会话。
    @param adapter 受保护的来源适配器。
    @param config 当前闲置及清洗规则。
    @param now 允许外发时刻的 UTC 毫秒。
    @param verified 此次复核已通过的会话。
    @return 无法确认完整安全性的会话 ID 集合。
    """
    invalid = set()
    for sid, ref, thread, expected in plan.sessions:
        if sid in verified:
            continue
        try:
            snapshot = adapter.read_thread(ref, thread)
            if snapshot and not snapshot.busy and not snapshot.excluded and now - snapshot.last_activity >= config.source["idle_seconds"] * 1000:
                events, identity = prepare_snapshot(config, ref, snapshot)
                if identity == expected and not any(classify_sensitivity(e.excerpt) for e in events):
                    verified.add(sid)
                    continue
        except EmemError:
            pass
        invalid.add(sid)
    return invalid


def _same_config(config: Config) -> bool:
    """
    外发前和提交前重新读取授权；配置不可用时关闭外发路径。

    @param config 构造当前方案所用的配置。
    @return 当前实际生效的设置是否与方案一致。
    """
    try:
        return load_config(config.home) == config
    except EmemError:
        return False


def _store(con, item: BriefInput, result: CompactResult, mode: str, now: int, provider: str,
           reason: str | None) -> None:
    """
    将正文与当前输入指纹绑定；正式整理才替换基线并触发全局联动。

    @param con 受命令锁保护的当前写事务。
    @param item 淘汰完成后的当前作用域输入。
    @param result 结构化简报及限制状态。
    @param mode 简报生成模式。
    @param now 正文提交时间。
    @param provider 实际生成正文的供应商。
    @param reason 降级的稳定原因，非降级时为 None。
    @return 无。
    """
    formal = mode != "provisional"
    if formal and item.pid != 1:
        invalidate_briefs(con, {item.pid}, pending_global=True)
    con.execute("""
        INSERT INTO briefs(project_id,brief_json,source_hash,generated_at,provider,mode,fallback_reason,limited,last_compacted_at)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET
          brief_json=excluded.brief_json,source_hash=excluded.source_hash,generated_at=excluded.generated_at,
          provider=excluded.provider,mode=excluded.mode,fallback_reason=excluded.fallback_reason,limited=excluded.limited,
          last_compacted_at=coalesce(excluded.last_compacted_at,briefs.last_compacted_at),pending_global=0
        """, (item.pid, result.brief_json, item.source_hash, now, provider, mode, reason, result.limited, now if formal else None))
    if formal:
        con.execute("DELETE FROM brief_baseline WHERE project_id=?", (item.pid,))
        con.executemany("INSERT INTO brief_baseline VALUES(?,?)", ((item.pid, f["id"]) for f in item.facts))
    bump_revision(con)


def _process(con, config: Config, item: BriefInput, projects: list[BriefInput], trigger: str, provider,
             budget: BudgetManager, adapter, clock, external_allowed: bool, detail: dict) -> None:
    """
    处理一个作用域，在外部调用前后以不同短事务预占与提交。

    @param con 不跨 I/O 持事务的 SQLite 写连接。
    @param config 本轮方案的当前配置。
    @param item 本轮待处理作用域和快照。
    @param projects 关联的活跃项目输入。
    @param trigger 当前稳定触发标签。
    @param provider 选中的供应商。
    @param budget 两阶段共用账本。
    @param adapter 实际外发前使用的来源复核适配器。
    @param clock 每个阶段的实际 UTC 毫秒时钟。
    @param external_allowed 当前同步是否允许真实发送。
    @param detail 原地更新实际执行结果的明细。
    @return 无。
    @throws sqlite3.Error 数据库事务异常，不伪装为成功降级。
    """
    now = clock()
    if trigger in {"not_due", "empty"}:
        if trigger == "empty" and item.stored and (item.stored["brief_json"] is not None or item.pending_global):
            with transaction(con):
                invalidate_briefs(con, {item.pid})
                con.execute("UPDATE briefs SET pending_global=0 WHERE project_id=?", (item.pid,))
                bump_revision(con)
            detail["action"] = "clear"
        return

    reason = None
    if trigger in FORMAL and provider.name != "rule_only":
        reason = _provider_config_reason(provider) if external_allowed else "snapshot_changed"
        if reason is None:
            checked, unavailable = set(), set()
            plan = _build_packet(con, item, projects, provider, config, unavailable)
            while not plan.reason:
                rejected = _unverified(plan, adapter, config, clock(), checked)
                if not rejected:
                    break
                unavailable.update(rejected)
                plan = _build_packet(con, item, projects, provider, config, unavailable)
            detail["limited"] = plan.limited
            reason = plan.reason

        if reason is None:
            now = clock()
            with transaction(con):
                current = collect_inputs(con, config, now).get(item.pid)
                if not _same_config(config) or current is None or current.source_hash != item.source_hash:
                    detail["reason"] = "snapshot_changed"
                    return
                ledger, reason = budget.reserve_compact(item.pid, plan.key, now, plan.units, config.limits.max_output_tokens)
            if ledger is not None:
                _request(con, config, item, plan, provider, budget, ledger, adapter, clock, now, detail)
                return

    mode = "provisional" if trigger == "changed" else "fallback" if reason else "local"
    result = local_brief(item, projects)
    now = clock()
    with transaction(con):
        current = collect_inputs(con, config, now).get(item.pid)
        if not _same_config(config) or current is None or current.source_hash != item.source_hash:
            detail["reason"] = "snapshot_changed"
            return
        _store(con, item, replace(result, limited=result.limited or detail["limited"]), mode, now, "rule_only", reason)

    detail.update(action=mode, reason=reason, limited=result.limited or detail["limited"])


def _request(con, config: Config, item: BriefInput, plan: RequestPlan, provider, budget: BudgetManager,
             ledger: int, adapter, clock, started: int, detail: dict) -> None:
    """
    调用一次外部生成并完成实际用量、快照复核与整理提交。

    @param con 未持数据库事务的命令写连接。
    @param config 本轮发送使用的已验证配置。
    @param item 预占时的作用域指纹。
    @param plan 实际发送输入及其来源证明。
    @param provider 负责 I/O 的供应商。
    @param budget 与预占相同的计费口径。
    @param ledger 本轮请求账本 ID。
    @param adapter 当前来源复核适配器。
    @param clock UTC 毫秒时钟。
    @param started 请求预占时间。
    @param detail 原地更新的调用及提交明细。
    @return 无。
    @throws sqlite3.Error 整理写事务失败；依然尽可能结算实际调用。
    """
    result = reason = None
    try:
        response = provider.generate(plan.packet, config.limits)
    except ProviderError as exc:
        detail["provider_calls"] = int(exc.sent)
        usage = exc.usage if exc.sent else Usage(0, 0)
        reason = exc.code
    else:
        detail["provider_calls"] = 1
        usage = response.usage
        try:
            result = validate_compact_result(response.payload, plan.packet)
            if item.pid == 1:
                body = json.loads(result.brief_json)
                supported = {}
                for fact in plan.packet.facts:
                    for sentence in summary_sentences(fact.text):
                        supported.setdefault(statement_key(sentence), sentence)
                returned = [statement_key(s) for s in summary_sentences(body["preferences"])]
                if not supported or len(returned) != len(supported) or set(returned) != supported.keys():
                    body["preferences"], clipped = profile_text(supported.values())
                    result = replace(result, brief_json=canonical_json(body), limited=result.limited or clipped)
        except EmemError as exc:
            reason = exc.code

    ended_at = max(started, clock())
    source_changed = bool(detail["provider_calls"] and _unverified(plan, adapter, config, ended_at, set()))
    finished_at = max(ended_at, clock())

    try:
        with transaction(con):
            current = collect_inputs(con, config, finished_at)
            fresh = current.get(item.pid)
            changed = (source_changed or not _same_config(config) or fresh is None or fresh.source_hash != item.source_hash)
            budget.settle_entry(ledger, ended_at, usage, reason or ("snapshot_changed" if changed else None))
            if changed:
                detail["reason"] = "snapshot_changed"
                return

            projects = active_projects(current)
            if result is None:
                result = local_brief(fresh, projects)
            if result.retirements:
                apply_retirements(con, fresh.pid, result.retirements, finished_at)
                fresh = collect_inputs(con, config, finished_at)[item.pid]
            if item.pid == 1:
                result = fit_global(result, {p.key: p.name for p in projects})
            mode = "fallback" if reason else "external"
            limited = plan.limited or result.limited
            _store(con, fresh, replace(result, limited=limited), mode, finished_at, "rule_only" if reason else provider.name, reason)
    except sqlite3.Error:
        with suppress(sqlite3.Error), transaction(con):
            budget.settle_entry(ledger, ended_at, usage, reason or "E_STORAGE")
        raise

    detail.update(action=mode, reason=reason, limited=limited, retired=len(result.retirements))


def fit_report(data: dict) -> dict:
    """
    保留完整汇总，只移除超出 CLI 限额的尾部明细。

    @param data 阶段实际计数和明细，独立命令可包含渲染结果。
    @return 不超过 16000B 的完整 JSON 对象。
    """
    while conservative_units(canonical_json(data)) + 1 > RESPONSE_BYTES:
        data["items"].pop()
        data["truncated"] = True
    return data


def compact(con, config: Config, now: int, *, selected: int | None = None, dry_run: bool = False, force: bool = False,
            external_allowed: bool = True, adapter=None, clock=now_ms, progress: Callable[[], None] | None = None) -> dict:
    """
    先逐项目整理再至多一次全局；预演固定只读快照并累计预算。

    @param con 命令写锁保护的写连接，或尚未开启事务的只读连接。
    @param config 当前 Home 和 Provider 设置。
    @param now 本轮节奏判断统一使用的 UTC 毫秒。
    @param selected 指定作用域 ID，None 处理全部当前作用域。
    @param dry_run 是否仅在单一只读快照估算。
    @param force 是否跳过数量与时间门槛。
    @param external_allowed scan 失败时禁止外发但仍可本地整理。
    @param adapter 实际复核使用的隔离适配器，默认按当前设置创建。
    @param clock 实际执行用的 UTC 毫秒时钟。
    @param progress 可选的同步进度回调，在实际作用域处理完毕后于事务外执行。
    @return 有界的阶段明细及真实或预演计数。
    @throws EmemError 无法安全读取或写入独立记忆库。
    """
    data = {"scope": "all" if selected is None else "global" if selected == 1 else "project",
            "dry_run": dry_run, "force": force, "selected": 0, "due": 0, "refreshed": 0, "provisional": 0,
            "skipped": 0, "retired": 0, "provider_calls": 0, "fallback": 0, "degraded": False,
            "reasons": {}, "items": [], "truncated": False}
    budget, provider = BudgetManager(con, config), make_distiller(config)
    planned, reasons = {}, Counter()

    try:
        migration_required = False
        if dry_run:
            if not con.in_transaction:
                con.execute("BEGIN")
            data.update(estimated_provider_calls=0, estimate_is_exact=True, source_revalidated=False, would_retire=None)
            migration_required = schema_version(con) == 1
            data["budget"] = budget.summarize(now)
            if migration_required:
                data["migration_required"] = True
        else:
            recover_interrupted_calls(con, clock())
            with transaction(con):
                expire_facts(con, now)
            if provider.name != "rule_only" and adapter is None and external_allowed:
                adapter = SOURCES[config.source["adapter"]](config)

        current = collect_inputs(con, config, now)
        if selected is not None and selected not in current:
            raise EmemError("E_NOT_FOUND")
        if selected is None:
            pids = [p.pid for p in active_projects(current)]
            pids.extend(p.pid for p in current.values() if p.pid != 1 and not p.facts and p.stored is not None
                        and (p.stored["brief_json"] is not None or p.pending_global))
        else:
            pids = [] if selected == 1 else [selected]
        if 1 in current:
            pids.append(1)
        changed_project = refreshed_project = False

        for pid in pids:
            item = current[pid]
            projects = active_projects(current) if pid == 1 else []
            linked = pid == 1 and (item.pending_global or refreshed_project)
            only_link = pid == 1 and selected not in {None, 1}
            if only_link and not (linked or changed_project):
                continue

            has_input = bool(item.facts or projects)
            trigger = ("empty" if not has_input else "project_refresh" if linked else
                       "force" if force and not only_link else (None if only_link else item.due(now))
                       or ("changed" if item.body is None else "not_due"))
            detail = {"scope": "global" if pid == 1 else "project", "project": item.key, "project_name": item.name,
                      "active_facts": len(item.facts), "new_active": len(item.new), "trigger": trigger,
                      "action": "skip", "provider_calls": 0, "retired": 0, "limited": False, "reason": None}
            data["items"].append(detail)
            data["selected"] += 1
            formal = trigger in FORMAL
            data["due"] += int(formal)

            if dry_run:
                action = "local" if formal else "provisional" if trigger == "changed" else "skip"
                units = maximum = 0
                if formal and provider.name != "rule_only":
                    reason = _provider_config_reason(provider)
                    if reason is None:
                        plan = _build_packet(con, item, projects, provider, config, set())
                        units, maximum = plan.units, plan.packet.max_retirements
                        reason = plan.reason
                        if reason is None and not migration_required:
                            reason = budget.compact_replay_blocker(pid, plan.key)
                        if reason is None:
                            reason = budget.preview_reservation(data["budget"], planned, units, config.limits.max_output_tokens)
                        detail["limited"] = plan.limited
                    action = "fallback" if reason else "external"
                    detail["reason"] = reason
                    if pid == 1 and (changed_project or any(p.body is None for p in projects)):
                        data["estimate_is_exact"] = False
                detail.update(planned_action=action, estimated_input_units=units, max_retirements=maximum)
                if pid != 1:
                    changed_project |= action != "skip"
                    refreshed_project |= formal
            else:
                _process(con, config, item, projects, trigger, provider, budget, adapter, clock, external_allowed, detail)
                action = detail["action"]
                if pid != 1 and action in {"local", "fallback", "external", "provisional", "clear"}:
                    refreshed_project |= action in {"local", "fallback", "external"}
                    changed_project = True
                    current = collect_inputs(con, config, clock())
                data["refreshed"] += int(action in {"local", "external", "fallback"})
                data["provisional"] += int(action == "provisional")
                data["fallback"] += int(action == "fallback")
                if progress is not None and (action != "skip" or trigger in FORMAL):
                    progress()

            if detail["reason"]:
                reasons[detail["reason"]] += 1
            data["skipped"] += int(action in {"skip", "clear"})
            data["provider_calls"] += detail["provider_calls"]
            data["retired"] += detail["retired"]

        if dry_run:
            data["estimated_provider_calls"] = planned.get("calls", 0)
        data["reasons"] = dict(reasons)
        data["degraded"] = bool(compact_sync_error(reasons) or "circuit_open" in reasons or budget.circuit_state(now)["open"])
        return fit_report(data)
    except sqlite3.Error:
        data["provider_calls"] = sum(i["provider_calls"] for i in data["items"])
        data["reasons"] = dict(reasons)
        data["degraded"] = True
        raise EmemError("E_STORAGE", compact=fit_report(data)) from None
    finally:
        if dry_run:
            con.rollback()
