"""
只读存储、供应商、调度与同步心跳诊断。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import os
import pwd
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from .briefs import brief_status
from .budget import BudgetManager
from .config import PROVIDERS, Config, managed_path
from .database import check_features
from .distillers import make_distiller
from .distillers.base import ProviderError
from .errors import EmemError
from .facts import enabled_projects
from .launchd import LABEL, launch_directory
from .schema import schema_version
from .sources import SOURCES
from .util import DAY_MS, atomic_write, canonical_json, clip_bytes, iso_time

HEARTBEAT_FILE = "run/health.json"
MAX_HEARTBEAT_AT = 253402214399999
MAX_HEARTBEAT_BYTES = 8192
MAX_CIRCUIT_RESETS = 64
MAX_CIRCUIT_RESET_KEY_BYTES = 512
WARNINGS = {"never_synced": "未同步", "stale": "同步心跳超时", "degraded": "同步异常", "circuit_open": "外部模型熔断"}


def _valid_circuit_resets(raw: object) -> list[tuple[str, int]]:
    """
    过滤损坏水位，按时间从新到旧排序；只允许 Qoder 的默认模型使用空标识。

    @param raw 心跳或待合并更新中的原始字段。
    @return 合法的供应商与模型键、UTC 毫秒水位列表。
    """
    if type(raw) is not dict:
        return []
    valid = []
    for key, at in raw.items():
        if (type(key) is not str or len(key) > MAX_CIRCUIT_RESET_KEY_BYTES
                or type(at) is not int or not 0 <= at <= MAX_HEARTBEAT_AT):
            continue
        provider, sep, model = key.partition(":")
        if (not sep or provider not in PROVIDERS or provider == "rule_only" or "\x00" in model
                or (not model and provider != "qoder_cli") or model != model.strip()):
            continue
        try:
            if len(canonical_json(key).encode()) <= MAX_CIRCUIT_RESET_KEY_BYTES:
                valid.append((key, at))
        except UnicodeError:
            continue
    return sorted(valid, key=lambda item: item[1], reverse=True)


def _reject_json_constant(text: str) -> None:
    """
    拒绝标准 JSON 不允许的非有限数值字面量。

    @param text JSON 解码器识别出的 NaN 或无穷大。
    @return 无，此解析分支始终失败。
    @throws ValueError 非标准数值字面量。
    """
    raise ValueError(text)


def read_heartbeat_snapshot(config: Config, *, strict: bool) -> tuple[bytes | None, dict]:
    """
    从同一次有界读取取得原始字节及已校验字段；严格模式仅在文件缺失时返回空状态。

    @param config 当前运行目录。
    @param strict 是否拒绝不可读取或不是有效 JSON 对象的文件。
    @return 原始字节及心跳字段；没有可用文件时为 None 和空字典。
    @throws EmemError 严格模式下无法安全读取或解析现存的心跳文件。
    """
    try:
        with managed_path(config.home, HEARTBEAT_FILE).open("rb") as stream:
            raw = stream.read(MAX_HEARTBEAT_BYTES + int(strict))
        if len(raw) > MAX_HEARTBEAT_BYTES:
            raise ValueError
        payload = json.loads(raw, parse_constant=_reject_json_constant if strict else None)
        if type(payload) is not dict:
            raise ValueError
        marker = {k: payload[k] for k in ("last_scan_at", "last_sync_at", "sync_progress_at")
                  if type(payload.get(k)) is int and 0 <= payload[k] <= MAX_HEARTBEAT_AT}
        error = payload.get("sync_error")
        if type(error) is str and len(error) <= 40:
            marker["sync_error"] = error
        resets = _valid_circuit_resets(payload.get("circuit_reset_at"))
        if resets:
            marker["circuit_reset_at"] = dict(resets[:MAX_CIRCUIT_RESETS])
        return raw, marker
    except FileNotFoundError:
        return None, {}
    except (ValueError, OSError, EmemError, RecursionError):
        if strict:
            raise EmemError("E_STORAGE") from None
        return None, {}


def read_heartbeat(config: Config) -> dict:
    """
    读取小型原子心跳文件，损坏、不可读或缺失时返回空状态。

    @param config 当前运行目录。
    @return 仅含有效的心跳字段。
    """
    return read_heartbeat_snapshot(config, strict=False)[1]


def circuit_reset_at(config: Config, provider: str, model: str) -> int | None:
    """
    查询实际供应商与模型的重置水位，不写入或修复心跳。

    @param config 当前运行目录配置。
    @param provider 实际供应商名称。
    @param model 实际模型标识，Qoder 默认模型为空串。
    @return 重置水位的 UTC 毫秒；无有效水位时为 None。
    """
    return read_heartbeat(config).get("circuit_reset_at", {}).get(f"{provider}:{model}")


def record_heartbeat(config: Config, *, scan_at: int | None = None, sync_at: int | None = None,
                     sync_error: str | None = None, progress_at: int | None = None,
                     circuit_reset_at: dict[str, int] | None = None, clear_sync_error: bool = False,
                     marker: dict | None = None) -> None:
    """
    由持写锁的命令原子更新心跳和重置水位，查询和预演不会写入。

    @param config 当前运行目录。
    @param scan_at 最近一次成功 scan 的 UTC 毫秒。
    @param sync_at 最近一次完成 sync 的 UTC 毫秒，包括受控失败。
    @param sync_error 本轮完成结果的降级原因；仅在写入 sync_at 时更新。
    @param progress_at 同步中途最近一次真实推进的 UTC 毫秒。
    @param circuit_reset_at 本轮要合并的供应商与模型重置水位。
    @param clear_sync_error 是否显式清除同步错误，不推进心跳。
    @param marker 可就地更新的已校验心跳字段；缺省时现读。
    @return 无。
    @throws EmemError 待合并水位无效或心跳文件无法保存。
    """
    marker = read_heartbeat(config) if marker is None else marker
    if scan_at is not None:
        marker["last_scan_at"] = scan_at
    if sync_at is not None:
        marker["last_sync_at"] = sync_at
        marker.pop("sync_progress_at", None)
        if sync_error:
            marker["sync_error"] = sync_error
        else:
            marker.pop("sync_error", None)
    elif progress_at is not None:
        marker["sync_progress_at"] = progress_at
    if clear_sync_error:
        marker.pop("sync_error", None)

    resets = marker.get("circuit_reset_at", {})
    if circuit_reset_at:
        updates = _valid_circuit_resets(circuit_reset_at)
        if len(updates) != len(circuit_reset_at):
            raise EmemError("E_CONFIG")
        merged = dict(updates)
        for key, at in resets.items():
            merged.setdefault(key, at)
        resets = marker["circuit_reset_at"] = dict(list(merged.items())[:MAX_CIRCUIT_RESETS])

    try:
        while len(data := (canonical_json(marker) + "\n").encode()) > MAX_HEARTBEAT_BYTES:
            if not resets:
                raise EmemError("E_STORAGE")
            resets.popitem()
        atomic_write(managed_path(config.home, HEARTBEAT_FILE), data)
    except (OSError, EmemError, UnicodeError):
        raise EmemError("E_STORAGE") from None


def distill_sync_error(reasons: dict[str, int]) -> str | None:
    """
    区分留在本地的正常保护与应记录到同步心跳的蒸馏故障。

    @param reasons 本轮任务各原因的计数，含废弃任务。
    @return 首个实际故障；熔断由账本实时判断，不写入心跳。
    """
    local_or_obsolete = {"sensitive_evidence", "project_not_authorized", "E_CANDIDATE_INVALID",
                         "snapshot_changed", "project_excluded", "circuit_open"}
    return next((reason for reason in reasons if reason not in local_or_obsolete), None)


def compact_sync_error(reasons: dict[str, int]) -> str | None:
    """
    识别整理阶段需要写入同步心跳的预算和供应商故障。

    @param reasons 当前整理阶段的稳定原因及计数。
    @return 首个应写入心跳的故障；正常保护与实时熔断不写心跳。
    """
    return next((reason for reason in reasons if reason.startswith("E_PROVIDER_")
                 or reason in {"budget_exhausted", "E_BUDGET_PRICE_MISSING"}), None)


def _sync_health(marker: dict, config: Config, now: int, circuit: dict) -> dict:
    """
    根据实际 sync 时点及熔断，区分从未同步、心跳超时、降级与健康。

    @param marker 已加载心跳。
    @param config 后台间隔和展示时区。
    @param now UTC 毫秒。
    @param circuit 当前供应商的轻量熔断信息。
    @return 状态、时点及阈值。
    """
    previous = marker.get("last_sync_at")
    if type(previous) is not int or not 0 <= previous <= min(now, MAX_HEARTBEAT_AT):
        previous = None
    progress = marker.get("sync_progress_at")
    if type(progress) is not int or not (previous or 0) <= progress <= min(now, MAX_HEARTBEAT_AT):
        progress = None

    tolerance = config.schedule["interval_seconds"] * 2
    reference = progress if progress is not None else previous
    age = now - reference if reference is not None else None
    error = marker.get("sync_error")
    state = ("stale" if age is not None and age > tolerance * 1000 else "never_synced" if previous is None
             else "degraded" if error or circuit["open"] else "healthy")
    result = {"state": state, "last_sync_at": iso_time(previous, config.tz),
              "age_seconds": age // 1000 if age is not None else None, "stale_after_seconds": tolerance, "error": error}
    if progress is not None:
        result["last_progress_at"] = iso_time(progress, config.tz)
    return result


def _fallback_message(con, row: dict, now: int, budget: BudgetManager, fallbacks: list[dict]) -> str:
    """
    描述首选故障以及备选的实际接替、待复探或本地回退状态。

    @param con 当前只读记忆库连接。
    @param row 一条与当前配置匹配的阶段降级记录。
    @param now 当前 UTC 毫秒。
    @param budget 同一配置和账本的选路器。
    @param fallbacks 当前快照有效的阶段记录。
    @return 用于轻量健康提醒的单句文本。
    @throws sqlite3.Error 无法读取实际备选的账本状态。
    """
    stage = row["stage"]
    label = "蒸馏" if stage == "distill" else "归并"
    primary = clip_bytes(row["primary_model"], 160) or "供应商默认模型"
    fallback = clip_bytes(row["fallback_model"], 160)
    event = "已熔断" if row["error_code"] == "circuit_open" else "调用失败"
    route = budget.select_model(stage, now, fallbacks=fallbacks)
    if route.circuit["open"]:
        action = f"当前备选 {fallback} 不可用，已回退本地处理"
    else:
        latest = con.execute("""
            SELECT state,error_code FROM usage_ledger
            WHERE provider=? AND model=? AND started_at>=? AND (job_id IS NOT NULL)=?
            ORDER BY id DESC LIMIT 1
            """, (row["provider"], row["fallback_model"], row["failed_at"], stage == "distill")).fetchone()
        succeeded = latest is not None and latest["state"] != "reserved" and (
            latest["error_code"] is None or latest["error_code"].startswith("FILTERED:"))
        if route.model == row["primary_model"]:
            action = f"备选为 {fallback}，冷却已到期待复探首选"
        elif succeeded:
            action = f"已切换至备选 {fallback}"
        else:
            action = f"备选 {fallback} 尚未成功接替，未完成的请求回退本地处理"
    return f"{label}首选模型 {primary} {event}，{action}，请更换首选模型。"


def health_snapshot(con, config: Config, now: int, *, marker: dict | None = None) -> dict:
    """
    合成同口径的同步、熔断和模型降级健康快照；不访问来源或探测供应商。

    @param con 当前只读记忆库连接。
    @param config 后台周期与当前供应商和模型槽位。
    @param now 当前 UTC 毫秒。
    @param marker 已读取的心跳，缺省时现读。
    @return 同步状态、公开熔断、当前模型降级及合成告警。
    @throws sqlite3.Error 无法读取账本或阶段记录。
    """
    budget = BudgetManager(con, config)
    fallbacks = budget.model_fallbacks()
    circuit = budget.effective_circuit(now, fallbacks=fallbacks)
    health = _sync_health(read_heartbeat(config) if marker is None else marker, config, now, circuit)
    state = health["state"]
    code = "circuit_open" if circuit["open"] and state == "degraded" else state
    warning = None
    if code != "healthy":
        warning = {"code": code, "message": WARNINGS[code]}
        if circuit["open"] and code != "circuit_open":
            warning["circuit_open"] = True
    if fallbacks:
        message = " ".join(_fallback_message(con, row, now, budget, fallbacks) for row in fallbacks)
        if warning is None:
            warning = {"code": "model_fallback", "message": message}
        else:
            warning["message"] += "。" + message
    return {"sync": health, "circuit": circuit, "model_fallbacks": fallbacks, "health_warning": warning}


def health_warning(con, config: Config, now: int) -> dict | None:
    """
    轻量读命令复用状态快照的提醒，不探测 LaunchAgent 或来源库。

    @param con 查询已有的只读连接。
    @param config 后台周期与当前供应商和模型槽位。
    @param now 当前 UTC 毫秒。
    @return 合成告警；后台健康且无降级时为空。
    @throws sqlite3.Error 无法读取账本或阶段记录。
    """
    return health_snapshot(con, config, now)["health_warning"]


def _probe_launchctl(label: str) -> tuple[bool | None, int | None]:
    """
    只用 launchctl print 查询用户域中的服务，不装载或改变服务。

    @param label 固定 LaunchAgent 标签。
    @return 是否装载、上次退出码；无能力时返回未知。
    """
    if sys.platform != "darwin" or not Path("/bin/launchctl").is_file():
        return None, None
    try:
        proc = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True,
                              text=True, errors="replace", timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, None
    if proc.returncode:
        return (False, None) if "could not find service" in proc.stderr.lower() else (None, None)
    match = re.search(r"^\s*last exit code\s*=\s*(-?\d+)\b", proc.stdout, re.MULTILINE)
    return True, int(match[1]) if match else None


def check_scheduler(*, directory: Path | None = None,
                    probe: Callable[[str], tuple[bool | None, int | None]] | None = None) -> dict:
    """
    只读确认 plist 是否存在、装载状态及上次退出码；测试可注入探针。

    @param directory 用户级 plist 父目录覆盖，缺省使用当前 HOME。
    @param probe 只读查询函数，缺省为系统 launchctl print。
    @return 含安装/装载/退出状态的诊断对象。
    """
    target = directory or launch_directory()
    path = target / (LABEL + ".plist")
    present = not path.is_symlink() and path.is_file()
    if probe is None and directory is None and sys.platform == "darwin":
        # 登录域服务可以在 plist 被移除后继续运行；独立 HOME 不查询实际登录域。
        try:
            if Path(pwd.getpwuid(os.getuid()).pw_dir) == target.parent.parent:
                probe = _probe_launchctl
        except KeyError:
            pass
    loaded, last_exit = probe(LABEL) if probe is not None else (None, None)
    state = "loaded" if loaded else "missing" if not present else "unavailable" if loaded is None else "not_loaded"
    return {"plist_exists": present, "loaded": loaded, "last_exit_code": last_exit, "state": state}


def check_provider(config: Config) -> dict:
    """
    静态校验实际蒸馏首选的供应商配置，不启动进程或发送请求。

    @param config 当前设置。
    @return 选中的供应商及稳定的可用性诊断。
    @throws EmemError Qoder 运行目录不可安全访问。
    """
    provider = make_distiller(config, model=config.models["distill"]["primary"])
    error = None
    try:
        if provider.name == "qoder_cli":
            provider.executable()
        elif provider.name == "openai_compatible":
            provider.key(provider.endpoint())
        prices = config.budget
        if provider.name != "rule_only" and (prices["daily_cost_micro_cny"] or prices["monthly_cost_micro_cny"]) and not (
                prices["input_micro_cny_per_million_tokens"] and prices["output_micro_cny_per_million_tokens"]):
            error = "E_BUDGET_PRICE_MISSING"
    except ProviderError as exc:
        error = exc.code
    return {"name": provider.name, "available": error is None, "error": error,
            "external_scope": "disabled" if provider.name == "rule_only" else "all_eligible_local"}


def check_source(config: Config) -> dict:
    """
    用静态来源注册表验证受保护读取及所需 schema。

    @param config 当前配置，不访问远端或其他 Agent 数据源。
    @return 可序列化的来源诊断。
    """
    return asdict(SOURCES[config.source["adapter"]](config).check())


def check_storage(con) -> dict:
    """
    以只读方式核验独立库完整性与外键。

    @param con 当前 SQLite 只读连接。
    @return 整体布尔状态、schema 及外键错误数。
    """
    check = con.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
    failures = len(con.execute("PRAGMA foreign_key_check").fetchall())
    return {"ok": check and not failures, "schema_version": schema_version(con), "foreign_key_errors": failures}


def status(con, config: Config, now: int, *, scheduler_probe=None) -> dict:
    """
    获取数据库、队列、后台同步、调度和视图修订的只读摘要。

    @param con 已初始化的只读连接。
    @param config 当前配置。
    @param now UTC 毫秒。
    @param scheduler_probe 测试用的只读装载探针。
    @return 可序列化的系统状态，不泄漏来源或模型正文。
    """
    revision, rendered = con.execute("SELECT revision,rendered FROM view_state WHERE id=1").fetchone()
    facts = dict(con.execute("""
        SELECT CASE WHEN status='active' AND expires_at<=? THEN 'expired' ELSE status END AS effective,count(*)
        FROM facts GROUP BY effective
        """, (now,)).fetchall())
    jobs = dict(con.execute("SELECT state,count(*) FROM distill_jobs GROUP BY state").fetchall())
    recent = dict(con.execute("SELECT reason,count(*) FROM distill_jobs WHERE state='fallback' GROUP BY reason").fetchall())
    marker = read_heartbeat(config)
    health = health_snapshot(con, config, now, marker=marker)
    review = con.execute("""
        SELECT count(*) FROM facts WHERE kind='preference' AND status='active' AND occurred_at<=?
        """, (now - 180 * DAY_MS,)).fetchone()[0]
    return {"schema_version": schema_version(con), "projects": len(enabled_projects(con, config)),
            "sessions": con.execute("SELECT count(*) FROM sessions").fetchone()[0], "facts": facts, "jobs": jobs,
            "last_scan_at": iso_time(marker.get("last_scan_at"), config.tz), "last_sync_at": health["sync"]["last_sync_at"],
            **health, "models": config.models, "scheduler": check_scheduler(probe=scheduler_probe),
            "preference_review_due": review,
            "degraded": health["sync"]["state"] != "healthy", "fallback_reasons": recent,
            "views": {"revision": revision, "rendered_revision": rendered, "pending": revision != rendered},
            "briefs": brief_status(con, config, now)}


def doctor(con, config: Config, now: int, *, scheduler_probe=None) -> dict:
    """
    只读汇总 Python、SQLite、配置、本地来源、供应商和后台调度健康。

    @param con 运行库只读连接。
    @param config 当前已验证设置。
    @param now UTC 毫秒。
    @param scheduler_probe 可注入的只读调度探针。
    @return 能力和诊断，并与 status 共用心跳口径。
    """
    snapshot = status(con, config, now, scheduler_probe=scheduler_probe)
    sqlite = check_features()
    storage, source, provider = check_storage(con), check_source(config), check_provider(config)
    degraded = (snapshot["degraded"] or not storage["ok"] or source["error"] is not None
                or not provider["available"] or not all(sqlite[name] for name in ("trigram", "unicode61", "json")))
    return {"python": sys.version.split()[0], "sqlite": sqlite,
            "config": {"ok": True, "deprecated_keys": list(config.deprecated_keys)},
            "storage": storage, "source": source, "provider": provider,
            "scheduler": snapshot["scheduler"], "sync": snapshot["sync"], "circuit": snapshot["circuit"],
            "views": snapshot["views"], "briefs": snapshot["briefs"], "degraded": degraded}
