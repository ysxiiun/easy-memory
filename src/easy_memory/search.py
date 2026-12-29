"""
项目总览、近期事实与有硬预算的渐进检索。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
from collections import defaultdict
from collections.abc import Set
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path

from .config import Config
from .diagnostics import health_warning
from .errors import EmemError
from .facts import VALID, enabled_projects
from .preprocess import cjk_bigrams, redact
from .schema import schema_version
from .util import DAY_MS, as_datetime, canonical_json, conservative_units, estimate_tokens, iso_time, normalize_text

SEARCH_BYTES = 8000
RECENT_BYTES = 12000
SHOW_BYTES = 16000
MIN_SUMMARY_BYTES = 240
RECENT_QUALITY_WINDOW_MS = 3_600_000
SCOPE = """p.enabled=1 AND p.id IN (SELECT value FROM json_each(:enabled)) AND (:pid IS NULL OR p.id=:pid)
           AND (:kind IS NULL OR f.kind=:kind) AND f.occurred_at>=:since AND """ + VALID
CANDIDATE_TIES = "(f.origin='rule_only'), f.occurred_at DESC, f.id DESC"


def resolve_project(projects, *, key: str | None = None, cwd=None, required: bool = True):
    """
    显式项目按标识解析，路径按最长本机项目根匹配，不静默回退显式选择。

    @param projects 当前可用的项目行。
    @param key 可选项目 key、来源 ID 或精确名称。
    @param cwd 要解析的工作目录，未给出则采用当前目录。
    @param required 未匹配是否返回 E_NOT_FOUND。
    @return 唯一项目行或 None。
    @throws EmemError 项目不存在、路径无法解析或多个项目根同样匹配。
    """
    if key is not None:
        exact = [p for p in projects if p["project_key"] == key]
        match = exact or [p for p in projects if key in {p["external_id"], p["name"]}]
    else:
        try:
            directory = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
        except (OSError, ValueError, RuntimeError):
            raise EmemError("E_USAGE") from None
        matches = [(len(Path(p["root"]).parts), p) for p in projects if p["root"] and directory.is_relative_to(p["root"])]
        longest = max((n for n, _ in matches), default=0)
        match = [p for n, p in matches if n == longest]
    if len(match) > 1:
        raise EmemError("E_AMBIGUOUS_PROJECT")
    if match:
        return match[0]
    if required:
        raise EmemError("E_NOT_FOUND")
    return None


def _explicit_cwd_project(con, cwd, visible_ids: Set[int], *, required: bool = True) -> int | None:
    """
    以字面路径或真实目录身份确定最深登记层，仅在该层内按可见性判重。

    @param con 当前查询连接。
    @param cwd 用户显式指定的目录。
    @param visible_ids 已启用且未命中排除规则的项目 ID。
    @param required 未命中任何登记根时是否报错；不影响隐藏层的拒绝规则。
    @return 最深层唯一可见的项目 ID，允许缺省且未命中时返回 None。
    @throws EmemError 路径无效、最深层没有可见项目或可见项目不唯一。
    """
    try:
        directory = Path(cwd).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        raise EmemError("E_USAGE") from None
    identity_depths = {}
    for ancestor in (directory, *directory.parents):
        try:
            info = ancestor.stat()
        except OSError:
            continue
        identity_depths.setdefault((info.st_dev, info.st_ino), len(ancestor.parts))
    by_depth = defaultdict(list)
    for row in con.execute("SELECT id,root FROM projects WHERE root<>''"):
        root = Path(row["root"])
        if directory.is_relative_to(root):
            depth = len(root.parts)
        else:
            try:
                info = root.stat()
            except OSError:
                continue
            depth = identity_depths.get((info.st_dev, info.st_ino), 0)
        if depth:
            by_depth[depth].append(row["id"])
    if not by_depth and not required:
        return None
    visible = [pid for pid in by_depth.get(max(by_depth, default=0), ()) if pid in visible_ids]
    if not visible:
        raise EmemError("E_NOT_FOUND")
    if len(visible) > 1:
        raise EmemError("E_AMBIGUOUS_PROJECT")
    return visible[0]


def _fact_scope(con, config: Config, now: int, *, project, cwd, kind, since: int, prefer_current: bool = False):
    """
    显式目录先确定登记归属再验证可见性；隐式当前目录只参与评分。

    @param con 当前查询连接。
    @param config 当前的项目排除规则。
    @param now UTC 毫秒。
    @param project 可选的显式项目选择。
    @param cwd 可选的显式目录作用域。
    @param kind 可选的事实类型。
    @param since 包含的最早发生时间。
    @param prefer_current 是否推断当前项目以参与评分。
    @return 固定 SQL 的查询绑定值和可选的评分优先项目。
    @throws EmemError 显式项目不存在、不可见或不能唯一解析。
    """
    explicit = project is not None or cwd is not None
    allowed = enabled_projects(con, config)
    allowed_ids = [p["id"] for p in allowed]
    pid = None
    if cwd is not None and project is None:
        pid = _explicit_cwd_project(con, cwd, set(allowed_ids))
    elif explicit or prefer_current:
        chosen = resolve_project(allowed, key=project, required=explicit)
        pid = chosen["id"] if chosen else None
    return {"enabled": canonical_json(allowed_ids), "pid": pid if explicit else None,
            "kind": kind, "since": since, "now": now}, None if explicit else pid


def list_projects(con, config: Config, now: int, *, since: int = 0, limit: int = 20, include_empty: bool = False) -> dict:
    """
    按项目聚合当前有效事实；时间范围同时约束数量、类型和最新时点。

    @param con 私有只读连接。
    @param config 当前项目排除规则及时区。
    @param now UTC 毫秒。
    @param since 包含的最早发生时间。
    @param limit 返回的最大项目数。
    @param include_empty 是否列入范围内无有效事实的已登记项目。
    @return 最新在前的项目摘要，必要时附带健康提示。
    """
    allowed = enabled_projects(con, config)
    rows = con.execute(f"""
        WITH by_kind AS (
            SELECT f.project_id,f.kind,count(*) AS total,max(f.occurred_at) AS latest FROM facts f
            WHERE f.project_id IN (SELECT value FROM json_each(:enabled)) AND f.occurred_at>=:since AND {VALID}
            GROUP BY f.project_id,f.kind
        )
        SELECT p.project_key,p.name,coalesce(sum(k.total),0) AS total,max(k.latest) AS latest,
               json_group_object(k.kind,k.total) FILTER (WHERE k.kind IS NOT NULL) AS kinds
        FROM projects p LEFT JOIN by_kind k ON k.project_id=p.id
        WHERE p.enabled=1 AND p.id IN (SELECT value FROM json_each(:enabled))
        GROUP BY p.id HAVING :include_empty OR count(k.kind)>0
        ORDER BY latest DESC,p.project_key LIMIT :limit
        """, {"enabled": canonical_json([p["id"] for p in allowed]), "now": now, "since": since,
              "include_empty": include_empty, "limit": limit})
    result = {"items": [{"project": row["project_key"], "project_name": row["name"], "active_facts": row["total"],
                         "latest_time": iso_time(row["latest"], config.tz), "kinds": json.loads(row["kinds"])}
                        for row in rows]}
    warning = health_warning(con, config, now)
    if warning is not None:
        result["health_warning"] = warning
    return result


def fts_literal(text: str) -> str:
    """
    将用户文字作为 FTS5 字面字符串，不接受查询运算符。

    @param text 已规范化的查询或二元词。
    @return 转义内部引号后的 FTS5 短语。
    """
    return '"' + text.replace('"', '""') + '"'


def _fts(con, table: str, expression: str, params: dict):
    """
    在候选上限前复核完整字面量，并在同等 BM25 匹配中优先保留高质量来源。

    @param con 已注册正文规范化函数的只读数据库连接。
    @param table 固定索引表名。
    @param expression 已转义的 FTS 表达式。
    @param params 作用域、时间和字面查询的绑定值。
    @return 依匹配度及同分次序返回事实与项目归属。
    """
    return con.execute(f"""
        SELECT f.*,p.project_key,p.name AS project_name,bm25({table}) AS rank FROM {table}
        JOIN facts f ON f.id={table}.rowid JOIN projects p ON p.id=f.project_id
        WHERE {table} MATCH :q AND {SCOPE} AND instr(emem_normalize(f.body),:text)>0
        ORDER BY rank,{CANDIDATE_TIES} LIMIT 100
        """, {**params, "q": expression}).fetchall()


def rank_results(rows: dict, lexical: dict, exact: set, preferred: int | None, now: int):
    """
    在字面与精确实体召回内优先人工和外部蒸馏结果，降低规则摘录的权重。

    @param rows 各路合并后每个 ID 对应的事实行。
    @param lexical 全文或短词回退的归一化名次分数。
    @param exact 精确实体匹配的事实 ID。
    @param preferred 隐式推断的当前项目。
    @param now UTC 毫秒。
    @return 评分降序、发生时间降序、公开 ID 升序的事实列表。
    """
    scores = []
    for key, row in rows.items():
        quality = row["origin"] != "rule_only"
        fresh = 1 / (1 + max(0, now - row["occurred_at"]) / DAY_MS / 30)
        score = 0.32 * lexical.get(key, 0) + 0.24 * (key in exact)
        score += 0.10 * (row["project_id"] == preferred) + 0.20 * quality + 0.14 * fresh
        scores.append((-score, -row["occurred_at"], row["public_id"], row))
    return [r[-1] for r in sorted(scores)]


def _effective_status(row, now: int) -> str:
    """
    只读时反映已到期但后台尚未落库的状态。

    @param row 事实行。
    @param now UTC 毫秒。
    @return 当前查询时间下的状态。
    """
    return "expired" if row["status"] == "active" and row["expires_at"] is not None and row["expires_at"] <= now else row["status"]


def _json_size(value) -> int:
    """
    按 CLI 的紧凑 UTF-8 JSON 计算对象大小。

    @param value 待序列化的响应或其组成部分。
    @return 包含 JSON 转义但不含末尾换行的字节数。
    """
    return conservative_units(canonical_json(value))


def _clip_summary(text: str, width: int) -> str:
    """
    为实际超出预算的摘要保留完整字符前缀。

    @param text 已知超宽的非空摘要。
    @param width 字符串内部的转义预算，至少为 MIN_SUMMARY_BYTES。
    @return 带省略号且保留正文的前缀。
    """
    used = len("…".encode())
    for i, char in enumerate(text):
        used += _json_size(char) - 2
        if used > width:
            return text[:i] + "…"
    return text


def _item(row, config: Config, now: int, *, include_origin: bool = False) -> dict:
    """
    生成带稳定 ID、毫秒时间与可读项目名的单条摘要。

    @param row 事实行及项目归属。
    @param config 展示时区。
    @param now UTC 毫秒。
    @param include_origin 是否附上事实来源。
    @return 完整单行摘要及元数据。
    """
    text = " ".join(row["body"].split())
    item = {"public_id": row["public_id"], "summary": text, "kind": row["kind"], "status": _effective_status(row, now),
            "estimated_tokens": estimate_tokens(text), "project": row["project_key"], "project_name": row["project_name"],
            "time": iso_time(row["occurred_at"], config.tz)}
    if include_origin:
        item["origin"] = row["origin"]
    return item


def format_with_budget(rows, config: Config, now: int, *, anchor=None, warning=None, truncated=False,
                       include_origin: bool = False) -> dict:
    """
    优先保留完整事实；超限时只缩略最后一条仍可读的摘要，不省略元数据或锚点。

    @param rows 按保留优先级排序的候选事实行。
    @param config 展示配置。
    @param now UTC 毫秒。
    @param anchor 时间线可选锚点；保留项按发生时间展示。
    @param warning 健康异常的单条轻量提示。
    @param truncated 候选数是否已被用户上限截断。
    @param include_origin 是否采用 recent 的来源字段和字节上界。
    @return 含换行不超过该命令安全上界的 JSON 对象。
    """
    budget = RECENT_BYTES if include_origin else SEARCH_BYTES
    items = [_item(row, config, now, include_origin=include_origin) for row in rows]
    result = {"items": items}
    if anchor is not None:
        result["anchor"] = _item(anchor, config, now)
    if warning is not None:
        result["health_warning"] = warning
    if truncated:
        result["truncated"] = True
    if _json_size(result) + 1 > budget:
        kept = result["items"] = []
        result["truncated"] = True
        remaining = budget - _json_size(result) - 1
        for item in items:
            room = remaining - bool(kept)
            size = _json_size(item)
            if size <= room:
                kept.append(item)
                remaining = room - size
                continue
            width = room - size + _json_size(item["summary"]) - 2
            if width >= MIN_SUMMARY_BYTES:
                summary = _clip_summary(item["summary"], width)
                shortened = {**item, "summary": summary, "estimated_tokens": estimate_tokens(summary)}
                if _json_size(shortened) <= room:
                    kept.append(shortened)
            break
    if anchor is not None:
        result["items"] = [item for _, item in sorted(zip(rows, result["items"]),
                          key=lambda pair: (pair[0]["occurred_at"], pair[0]["id"]))]
    return result


def search(con, config: Config, query: str, now: int, *, project=None, cwd=None, kind=None, since: int = 0, limit: int = 3) -> dict:
    """
    在已授权范围内合并 trigram、中文二元词、实体和短词回退。

    @param con 私有记忆库只读连接。
    @param config 当前筛选及心跳设置。
    @param query 直接使用的查询字面字符串。
    @param now UTC 毫秒。
    @param project 可选显式项目选择。
    @param cwd 可选显式目录作用域。
    @param kind 可选类型筛选。
    @param since 包含的最早发生时间。
    @param limit 请求的最大结果数。
    @return 有界结果，后台异常时包含一条 health_warning。
    @throws EmemError 查询为空、显式项目找不到或存在歧义。
    """
    text = normalize_text(query)
    if not text or len(text.encode()) > 4096 or "\x00" in text:
        raise EmemError("E_USAGE")
    params, preferred = _fact_scope(con, config, now, project=project, cwd=cwd, kind=kind, since=since, prefer_current=True)
    params["text"] = text
    rows, lexical = {}, defaultdict(float)
    grams = cjk_bigrams(text)
    con.create_function("emem_normalize", 1, normalize_text, deterministic=True)
    routes = []
    if len(text) >= 3:
        routes.append(_fts(con, "facts_fts", fts_literal(text), params))
    if grams:
        routes.append(_fts(con, "facts_cjk_fts", " AND ".join(fts_literal(g) for g in grams), params))
    if not routes:
        routes.append(con.execute(f"""
            SELECT f.*,p.project_key,p.name AS project_name,instr(emem_normalize(f.body),:text) AS rank
            FROM facts f JOIN projects p ON p.id=f.project_id
            WHERE {SCOPE} AND rank>0 ORDER BY rank,{CANDIDATE_TIES} LIMIT 100
            """, params).fetchall())
    for route in routes:
        position = 0
        for _, tied in groupby(route, key=lambda row: row["rank"]):
            group = list(tied)
            end = position + len(group)
            # 平分同分段原有的总权重，避免重复摘录各自拿到首位的字面分。
            score = sum(1 / (1 + i) for i in range(position, end)) / len(group)
            position = end
            for row in group:
                key = row["id"]
                rows[key] = row
                lexical[key] = max(lexical[key], score)
    exact = set()
    for row in con.execute(f"""
        SELECT f.*,p.project_key,p.name AS project_name FROM fact_entities e JOIN facts f ON f.id=e.fact_id
        JOIN projects p ON p.id=f.project_id WHERE e.entity=:text AND {SCOPE}
        ORDER BY {CANDIDATE_TIES} LIMIT 100
        """, params):
        rows[row["id"]] = row
        exact.add(row["id"])
    ranked = rank_results(rows, lexical, exact, preferred, now)
    return format_with_budget(ranked[:limit], config, now, warning=health_warning(con, config, now), truncated=len(ranked) > limit)


def recent(con, config: Config, now: int, *, project=None, cwd=None, kind=None, since: int = 0, limit: int = 10) -> dict:
    """
    无需关键词即可返回近期有效事实；时间相近时优先人工或外部蒸馏事实。

    @param con 私有只读连接。
    @param config 当前作用域规则和展示时区。
    @param now UTC 毫秒。
    @param project 可选的显式项目选择。
    @param cwd 可选的显式目录作用域。
    @param kind 可选的事实类型。
    @param since 包含的最早发生时间。
    @param limit 用户请求的最大行数。
    @return 附带来源且不超过 12,000 字节的结果。
    """
    params, _ = _fact_scope(con, config, now, project=project, cwd=cwd, kind=kind, since=since)
    rows = con.execute(f"""
        SELECT f.*,p.project_key,p.name AS project_name FROM facts f JOIN projects p ON p.id=f.project_id
        WHERE {SCOPE}
        ORDER BY f.valid_from - CASE WHEN f.origin='rule_only' THEN :quality_window ELSE 0 END DESC,
                 f.valid_from DESC,f.id DESC LIMIT :fetch
        """, {**params, "quality_window": RECENT_QUALITY_WINDOW_MS, "fetch": limit + 1}).fetchall()
    return format_with_budget(rows[:limit], config, now, warning=health_warning(con, config, now),
                              truncated=len(rows) > limit, include_origin=True)


def _anchor(con, config: Config, public_id: str):
    """
    定位已获授权的非删除事实，显式查询允许审计历史状态。

    @param con 当前私有数据库。
    @param config 当前项目黑名单。
    @param public_id 完整公开 ID。
    @return 事实与项目 key 行。
    @throws EmemError 不存在、已删除或项目不再可见。
    """
    allowed = {p["id"] for p in enabled_projects(con, config)}
    row = con.execute("""
        SELECT f.*,p.project_key,p.name AS project_name FROM facts f JOIN projects p ON p.id=f.project_id
        WHERE f.public_id=? AND f.status<>'deleted'
        """, (public_id,)).fetchone()
    if row is None or row["project_id"] not in allowed:
        raise EmemError("E_NOT_FOUND")
    return row


def timeline(con, config: Config, public_id: str, now: int, *, around: int = 2) -> dict:
    """
    只查看锚点同一项目同一自然日的相邻事实，不跨范围补满数量。

    @param con 私有只读连接。
    @param config 时区与作用域配置。
    @param public_id 时间线锚点。
    @param now UTC 毫秒。
    @param around 前后各自最大数量。
    @return 锚点和有界的同日条目。
    @throws EmemError 锚点不可见。
    """
    anchor = _anchor(con, config, public_id)
    local_day = as_datetime(anchor["occurred_at"], config.tz).date()
    bounds = [int(datetime(d.year, d.month, d.day, tzinfo=config.tz).timestamp() * 1000)
              for d in (local_day, local_day + timedelta(days=1))]
    live = " AND " + VALID if _effective_status(anchor, now) == "active" else ""
    previous, following = [], []
    for sign, order, target in (("<", "DESC", previous), (">", "ASC", following)):
        target.extend(con.execute(f"""
            SELECT f.*,p.project_key,p.name AS project_name FROM facts f JOIN projects p ON p.id=f.project_id
            WHERE f.project_id=:pid AND f.occurred_at>=:start AND f.occurred_at<:end AND f.status<>'deleted'{live}
              AND (f.occurred_at,f.id){sign}(:occurred,:id)
            ORDER BY f.occurred_at {order},f.id {order} LIMIT :around
            """, {"pid": anchor["project_id"], "start": bounds[0], "end": bounds[1], "now": now,
                  "occurred": anchor["occurred_at"], "id": anchor["id"], "around": around}))
    nearest = sorted(previous + following, key=lambda row: (abs(row["occurred_at"] - anchor["occurred_at"]),
                                                            row["occurred_at"], abs(row["id"] - anchor["id"])))
    return format_with_budget(nearest, config, now, anchor=anchor)


def _version_chain(con, row) -> list[str]:
    """
    从当前版本向前后遍历，同项目链按写入顺序返回。

    @param con 当前的事实查询快照。
    @param row 已验证可见的事实行。
    @return 从原版到最新版的完整公开 ID。
    """
    return [version[0] for version in con.execute("""
        WITH RECURSIVE chain(id) AS (
          SELECT :id UNION SELECT f.supersedes_id FROM facts f JOIN chain c ON f.id=c.id WHERE f.supersedes_id IS NOT NULL
          UNION SELECT f.id FROM facts f JOIN chain c ON f.supersedes_id=c.id
        ) SELECT f.public_id FROM chain c JOIN facts f ON f.id=c.id
          WHERE f.project_id=:project AND f.status<>'deleted' ORDER BY f.id
        """, {"id": row["id"], "project": row["project_id"]})]


def _locator_entries(rows, capacity: int):
    """
    保留来源定位与状态，只对单页也放不下的定位按字段切分。

    @param rows 当前事实的直接证据行。
    @param capacity 一页可用于版本及定位条目的序列化字节。
    @return 有序的完整或可重组定位条目。
    """
    for row in rows:
        header = {"id": "e_" + str(row["id"]), "source": row["origin"]}
        if row["role"] == "manual":
            yield header
            continue
        header.update(role=row["role"], available=bool(row["current"] and row["has_excerpt"]))
        fields = {k: redact(row[k]).text for k in ("thread_id", "run_id", "message_id") if row[k] is not None}
        locator = {**header, **fields}
        if _json_size(locator) <= capacity:
            yield locator
            continue
        for name, value in fields.items():
            # 片数不超过字符数，先为编号预留足够的位数，切分不受请求页号影响。
            base = {**header, "field": name, "fragment": "", "part": max(1, len(value)), "parts": max(1, len(value))}
            width = capacity - _json_size(base)
            parts, start, used = [], 0, 0
            for position, char in enumerate(value):
                size = _json_size(char) - 2
                if used + size > width:
                    parts.append(value[start:position])
                    start, used = position, 0
                used += size
            parts.append(value[start:])
            for i, fragment in enumerate(parts, 1):
                yield {**base, "fragment": fragment, "part": i, "parts": len(parts)}


def _detail_page(versions, locators, capacity: int, page: int) -> dict:
    """
    优先把版本链与定位合在一页，溢出时按相同容量连续排列。

    @param versions 从原版到最新版的公开 ID。
    @param locators 证据定位行。
    @param capacity 每页用于数组条目的 JSON 字节，含条目间逗号。
    @param page 请求的页号，从一开始。
    @return 当前页的条目及后续是否还有版本或证据。
    """
    empty = {"version_chain": [], "evidence": []}
    current = {field: [] for field in empty}
    pages = [current]
    remaining = capacity
    for field, entries in (("version_chain", versions), ("evidence", _locator_entries(locators, capacity))):
        for entry in entries:
            size = _json_size(entry)
            if size + bool(current[field]) > remaining:
                current = {key: [] for key in empty}
                pages.append(current)
                remaining = capacity
            remaining -= size + bool(current[field])
            current[field].append(entry)
    after = pages[page:]
    return {**(pages[page - 1] if page <= len(pages) else empty),
            "more_versions": any(p["version_chain"] for p in after), "more_evidence": any(p["evidence"] for p in after)}


def show(con, config: Config, public_id: str, now: int, *, evidence_page: int = 1) -> dict:
    """
    保留完整正文和双时间轴，版本与证据定位优先合页，超限才翻页。

    @param con 同一快照内的只读连接。
    @param config 展示时区与当前项目权限。
    @param public_id 要查看的完整事实 ID。
    @param now UTC 毫秒。
    @param evidence_page 从 1 开始的详情页号。
    @return 完整正文、时间、版本和证据定位。
    @throws EmemError ID 不可查看。
    """
    row = _anchor(con, config, public_id)
    versions = _version_chain(con, row)
    index = versions.index(public_id)
    locators = con.execute("""
        SELECT e.id,e.role,e.current,e.excerpt IS NOT NULL AS has_excerpt,e.message_id,e.run_id,s.thread_id,
               CASE WHEN e.role='manual' THEN 'manual' ELSE p.source END AS origin
        FROM fact_evidence x JOIN source_events e ON e.id=x.event_id LEFT JOIN sessions s ON s.id=e.session_id
        LEFT JOIN projects p ON p.id=s.project_id WHERE x.fact_id=? ORDER BY e.id
        """, (row["id"],)).fetchall()
    replacement = None
    if schema_version(con) >= 2:
        replacement = con.execute("""
            SELECT f.public_id FROM fact_retirements r JOIN facts f ON f.id=r.replaced_by
            WHERE r.old_id=? AND f.project_id=? AND f.status<>'deleted'
            """, (row["id"], row["project_id"])).fetchone()
    time_fields = ("occurred_at", "valid_from", "valid_to", "expires_at", "recorded_at", "retired_at")
    result = {"public_id": public_id, "project": row["project_key"], "project_name": row["project_name"],
              "kind": row["kind"], "status": row["status"], "body": row["body"], "origin": row["origin"],
              "supersedes": versions[index - 1] if index else None,
              "superseded_by": versions[index + 1] if index + 1 < len(versions) else None,
              "replaced_by": replacement[0] if replacement else None,
              "version_chain": [], "more_versions": False, "evidence_count": len(locators), "more_evidence": False,
              "evidence": [], **{name: iso_time(row[name], config.tz) for name in time_fields}}
    # 预留 expired 多出的一个字节，避免事实到期时改变同一快照的分页边界。
    if row["status"] == "active" and row["expires_at"] is not None:
        result["status"] = "expired"
    capacity = SHOW_BYTES - _json_size(result) - 1
    result["status"] = _effective_status(row, now)
    result.update(_detail_page(versions, locators, capacity, evidence_page))
    return result
