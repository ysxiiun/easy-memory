"""
双 FTS、实体精确匹配与有硬预算的渐进检索。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import Config
from .diagnostics import health_warning
from .errors import EmemError
from .facts import VALID, enabled_projects
from .preprocess import cjk_bigrams, redact
from .util import DAY_MS, as_datetime, canonical_json, clip_bytes, conservative_units, estimate_tokens, iso_time, normalize_text

SEARCH_UNITS = 600
SHOW_UNITS = 1200
SCOPE = """p.enabled=1 AND p.id IN (SELECT value FROM json_each(:enabled)) AND (:pid IS NULL OR p.id=:pid)
           AND (:kind IS NULL OR f.kind=:kind) AND f.occurred_at>=:since AND """ + VALID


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


def fts_literal(text: str) -> str:
    """
    将用户文字作为 FTS5 字面字符串，不接受查询运算符。

    @param text 已规范化的查询或二元词。
    @return 转义内部引号后的 FTS5 短语。
    """
    return '"' + text.replace('"', '""') + '"'


def _fts(con, table: str, expression: str, params: dict):
    """
    在过滤范围内取单路 BM25 名次；先核验完整字面量再限制条数。

    @param con 已注册正文规范化函数的只读数据库连接。
    @param table 固定索引表名。
    @param expression 已转义的 FTS 表达式。
    @param params 作用域、时间和字面查询的绑定值。
    @return 依确定顺序返回事实与项目键。
    """
    return con.execute(f"""
        SELECT f.*,p.project_key,bm25({table}) AS rank FROM {table}
        JOIN facts f ON f.id={table}.rowid JOIN projects p ON p.id=f.project_id
        WHERE {table} MATCH :q AND {SCOPE} AND instr(emem_normalize(f.body),:text)>0
        ORDER BY rank,f.id LIMIT 100
        """, {**params, "q": expression}).fetchall()


def rank_results(con, rows: dict, lexical: dict, exact: set, preferred: int | None, now: int):
    """
    用递减名次、精确实体、项目、证据与新鲜度合成确定性排序。

    @param con 当前查询连接。
    @param rows 各路合并后每个 ID 对应的事实行。
    @param lexical 全文或短词回退的归一化名次分数。
    @param exact 精确实体匹配的事实 ID。
    @param preferred 隐式推断的当前项目。
    @param now UTC 毫秒。
    @return 评分降序、发生时间降序、公开 ID 升序的事实列表。
    """
    scores = []
    for key, row in rows.items():
        if row["origin"] == "manual":
            quality = 1.0
        else:
            direct = con.execute("""
                SELECT 1 FROM fact_evidence x JOIN source_events e ON e.id=x.event_id
                WHERE x.fact_id=? AND e.role='user' AND e.current=1 AND e.excerpt IS NOT NULL LIMIT 1
                """, (key,)).fetchone()
            quality = (0.9 if row["origin"] == "rule_only" else 0.7) if direct else 0.0
        fresh = 1 / (1 + max(0, now - row["occurred_at"]) / DAY_MS / 30)
        score = 0.40 * lexical.get(key, 0) + 0.25 * (key in exact) + 0.15 * (row["project_id"] == preferred)
        score += 0.10 * quality + 0.10 * fresh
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


def _summary_times(ms: int, config: Config) -> tuple[str, ...]:
    """
    生成从本地高精度到 UTC 基本分钟级的 ISO 8601 展示档。

    @param ms 事实发生时点的 UTC 毫秒；不会修改存储值或排序值。
    @param config 时间展示的时区设置。
    @return 按优先级排列的有效时间字符串。
    """
    occurred = as_datetime(ms, config.tz)
    local = occurred.isoformat(timespec="seconds")
    precise = occurred.isoformat(timespec="milliseconds") if occurred.microsecond else local
    if local.endswith("+00:00"):
        local, precise = local[:-6] + "Z", precise[:-6] + "Z"
    utc = occurred.astimezone(UTC).isoformat(timespec="seconds")[:-6] + "Z"
    basic = utc.replace("-", "").replace(":", "")
    return precise, local, utc, basic, basic[:-3] + "Z"


def _item(row, stamp: str, width: int, now: int) -> dict:
    """
    为检索和时间线生成预算受控的单条摘要。

    @param row 事实行及项目 key。
    @param stamp 在结果中使用的时间档对应值。
    @param width 摘要字节上限。
    @param now UTC 毫秒。
    @return 公开 ID、摘要、类型、有效状态、时间、估算与项目归属。
    """
    norm = " ".join(row["body"].split())
    text = norm if conservative_units(norm) <= width else clip_bytes(norm, max(0, width - 3)) + "…"
    return {"public_id": row["public_id"], "summary": text, "kind": row["kind"],
            "status": _effective_status(row, now), "time": stamp,
            "estimated_tokens": estimate_tokens(text), "project": row["project_key"]}


def format_with_budget(rows, config: Config, now: int, *, anchor=None, warning=None, truncated=False) -> dict:
    """
    按最终 JSON 和末尾换行计预算；先缩摘要和时间，再减少条目。

    @param rows 按保留优先级排序的候选事实行。
    @param config 展示配置。
    @param now UTC 毫秒。
    @param anchor 时间线可选锚点；保留项按发生时间展示。
    @param warning 健康异常的单条轻量提示。
    @param truncated 候选数是否已被用户上限截断。
    @return 总序列化字节不超过 600 的结果对象。
    @throws EmemError 最小输出仍超过硬预算。
    """
    for count in range(len(rows), -1, -1):
        chosen = rows[:count]
        if anchor is not None:
            chosen = sorted(chosen, key=lambda row: (row["occurred_at"], row["id"])) + [anchor]
        options = [_summary_times(row["occurred_at"], config) for row in chosen]
        for stamps in (zip(*options) if options else ((),)):
            for width in (112, 80, 56, 32, 16, 6):
                items = [_item(row, stamp, width, now) for row, stamp in zip(chosen, stamps)]
                result = {"items": items[:count]}
                if anchor is not None:
                    result["anchor"] = items[-1]
                if warning is not None:
                    result["health_warning"] = warning
                if truncated or count < len(rows):
                    result["truncated"] = True
                if conservative_units(canonical_json(result) + "\n") <= SEARCH_UNITS:
                    return result
    raise EmemError("E_INTERNAL")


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
    projects = enabled_projects(con, config)
    explicit = project is not None or cwd is not None
    chosen = resolve_project(projects, key=project, cwd=cwd, required=explicit)
    pid = chosen["id"] if chosen else None
    params = {"enabled": canonical_json([p["id"] for p in projects]), "pid": pid if explicit else None,
              "kind": kind, "since": since, "now": now, "text": text}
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
            SELECT f.*,p.project_key FROM facts f JOIN projects p ON p.id=f.project_id
            WHERE {SCOPE} AND instr(emem_normalize(f.body),:text)>0
            ORDER BY instr(emem_normalize(f.body),:text),f.occurred_at DESC,f.id LIMIT 100
            """, params).fetchall())
    for route in routes:
        for rank, row in enumerate(route):
            key = row["id"]
            rows[key] = row
            lexical[key] = max(lexical[key], 1 / (1 + rank))
    exact = set()
    for row in con.execute(f"""
        SELECT f.*,p.project_key FROM fact_entities e JOIN facts f ON f.id=e.fact_id
        JOIN projects p ON p.id=f.project_id WHERE e.entity=:text AND {SCOPE} ORDER BY f.id LIMIT 100
        """, params):
        rows[row["id"]] = row
        exact.add(row["id"])
    ranked = rank_results(con, rows, lexical, exact, pid if not explicit else None, now)
    return format_with_budget(ranked[:limit], config, now, warning=health_warning(con, config, now), truncated=len(ranked) > limit)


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
        SELECT f.*,p.project_key FROM facts f JOIN projects p ON p.id=f.project_id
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
            SELECT f.*,p.project_key FROM facts f JOIN projects p ON p.id=f.project_id
            WHERE f.project_id=:pid AND f.occurred_at>=:start AND f.occurred_at<:end AND f.status<>'deleted'{live}
              AND (f.occurred_at,f.id){sign}(:occurred,:id)
            ORDER BY f.occurred_at {order},f.id {order} LIMIT :around
            """, {"pid": anchor["project_id"], "start": bounds[0], "end": bounds[1], "now": now,
                  "occurred": anchor["occurred_at"], "id": anchor["id"], "around": around}))
    nearest = sorted(previous + following, key=lambda row: (abs(row["occurred_at"] - anchor["occurred_at"]),
                                                            row["occurred_at"], abs(row["id"] - anchor["id"])))
    return format_with_budget(nearest, config, now, anchor=anchor)


def _locator_pages(rows, available: int) -> list[dict]:
    """
    按追加到完整详情后的剩余字节分页，不展示证据摘录。

    @param rows 数据库直接证据行。
    @param available 证据数组内单个对象可占用的序列化字节。
    @return 编号固定的完整或分段定位页列表。
    @throws EmemError 最小的证据定位片段也无法写入。
    """
    pages = []
    for row in rows:
        evidence_id = "e_" + str(row["id"])
        if row["role"] == "manual":
            pages.append({"id": evidence_id, "source": "manual"})
            continue
        fields = {k: redact(row[k]).text for k in ("thread_id", "run_id", "message_id") if row[k] is not None}
        locator = {"id": evidence_id, "source": row["origin"], "role": row["role"],
                   "available": bool(row["current"] and row["excerpt"]), **fields}
        if conservative_units(canonical_json(locator)) <= available:
            pages.append(locator)
            continue
        for name, value in {"source": row["origin"], **fields}.items():
            if not value:
                continue
            # 每段至少含一个字符，故 len(value) 是分页计数的保守上界。
            base = {"id": evidence_id, "field": name, "part": len(value), "parts": len(value), "fragment": ""}
            width = available - conservative_units(canonical_json(base))
            parts, start, used = [], 0, 0
            for position, char in enumerate(value):
                size = conservative_units(canonical_json(char)) - 2
                if size > width:
                    raise EmemError("E_INTERNAL")
                if used + size > width:
                    parts.append(value[start:position])
                    start, used = position, 0
                used += size
            parts.append(value[start:])
            pages.extend({**base, "fragment": fragment, "part": i, "parts": len(parts)}
                         for i, fragment in enumerate(parts, 1))
    return pages


def show(con, config: Config, public_id: str, now: int, *, evidence_page: int = 1) -> dict:
    """
    保留完整原子正文和双时间轴，只对证据定位分页以符合硬预算。

    @param con 私有只读连接。
    @param config 展示时区与当前项目权限。
    @param public_id 要查看的完整事实 ID。
    @param now UTC 毫秒。
    @param evidence_page 从 1 开始的定位页号。
    @return 完整正文、状态、版本及可继续翻页的证据对象。
    @throws EmemError ID 不可查看或基本详情不能符合内部预算。
    """
    row = _anchor(con, config, public_id)
    prev = con.execute("SELECT public_id FROM facts WHERE id=?", (row["supersedes_id"],)).fetchone()
    next_row = con.execute("SELECT public_id FROM facts WHERE supersedes_id=?", (row["id"],)).fetchone()
    locators = con.execute("""
        SELECT e.id,e.role,e.current,e.excerpt,e.message_id,e.run_id,s.thread_id,
               CASE WHEN e.role='manual' THEN 'manual' ELSE p.source END AS origin
        FROM fact_evidence x JOIN source_events e ON e.id=x.event_id LEFT JOIN sessions s ON s.id=e.session_id
        LEFT JOIN projects p ON p.id=s.project_id WHERE x.fact_id=? ORDER BY e.id
        """, (row["id"],)).fetchall()
    result = {"public_id": public_id, "project": row["project_key"], "kind": row["kind"],
              "status": _effective_status(row, now), "body": row["body"], "origin": row["origin"],
              "supersedes": prev[0] if prev else None, "superseded_by": next_row[0] if next_row else None,
              "evidence_count": len(locators), "more_evidence": False, "evidence": []}
    time_fields = ("occurred_at", "valid_from", "valid_to", "expires_at", "recorded_at", "retired_at")
    times = {name: iso_time(row[name], config.tz) for name in time_fields}
    result.update(times)
    available = SHOW_UNITS - conservative_units(canonical_json(result) + "\n")
    if available < (125 if locators else 0):
        # 转义后的正文无法缩短；合并同一时点的字段，为直接证据留出空间。
        groups = defaultdict(str)
        for code, name in zip("ofvxrt", time_fields):
            value = result.pop(name)
            if value is not None:
                groups[value] += code
        result["times"] = {codes: value for value, codes in groups.items()}
        available = SHOW_UNITS - conservative_units(canonical_json(result) + "\n")
    pages = _locator_pages(locators, available)
    result["more_evidence"] = evidence_page < len(pages)
    result["evidence"] = pages[evidence_page - 1:evidence_page]
    if conservative_units(canonical_json(result) + "\n") > SHOW_UNITS:
        raise EmemError("E_INTERNAL")
    return result
