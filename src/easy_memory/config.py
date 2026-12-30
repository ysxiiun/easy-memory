"""
运行目录与 TOML 配置验证，读命令不初始化文件。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import fnmatch
import json
import os
import re
import tomllib
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import EmemError
from .models import Limits
from .preprocess import sanitize_text
from .util import clip_bytes

PROVIDERS = {"rule_only", "qoder_cli", "openai_compatible"}
DEPRECATED_KEYS = {"distill": frozenset({"external_projects"}), "render": frozenset({"radar_days", "radar_projects"})}
DIRS = ("db", "views/daily", "views/projects", "views/global", "rules", "logs", "run")
RESERVED_BODY_KEYS = {"model", "messages", "stream", "tools", "tool_choice", "functions", "function_call",
                      "n", "max_tokens", "max_completion_tokens", "max_output_tokens", "headers",
                      "api_key", "apikey", "authorization", "token", "secret", "password", "access_token"}


@dataclass(frozen=True, slots=True)
class Config:

    """
    经过入口校验的配置及运行位置，适配器按表获取参数。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    home: Path

    general: dict

    source: dict

    distill: dict

    budget: dict

    render: dict

    schedule: dict

    tz: ZoneInfo | None

    deprecated_keys: tuple[str, ...] = ()

    @property
    def db(self) -> Path:
        """
        返回经过路径验证的私有事实库位置。

        @return 数据库绝对路径。
        """
        return managed_path(self.home, "db/memory.sqlite")

    @property
    def limits(self) -> Limits:
        """
        抽取蒸馏阶段共享的配置上限。

        @return 已校验的额度和 I/O 限制。
        """
        return Limits(**{name: self.distill[name] for name in Limits.__dataclass_fields__})

    @property
    def models(self) -> dict[str, dict[str, str]]:
        """
        统一解析实际供应商的阶段模型，保留模型标识的大小写及内部字符。

        @return 蒸馏和整理的首选及备选槽位；空备选表示未启用，不跨阶段继承。
        """
        settings = self.distill.get(self.distill["provider"], {})
        distill = settings.get("distill_model", "").strip() or settings.get("model", "").strip()
        compact = settings.get("compact_model", "").strip() or distill
        models = {}
        for stage, primary in (("distill", distill), ("compact", compact)):
            fallback = settings.get(f"{stage}_fallback_model", "").strip()
            models[stage] = {"primary": primary, "fallback": fallback if fallback != primary else ""}
        return models


def resolve_home(explicit=None) -> Path:
    """
    按显式参数、环境变量和默认个人目录的优先顺序规范化路径。

    @param explicit 命令行或调用方指定的 Home。
    @return 解析后的绝对路径。
    @throws EmemError 无法解析路径。
    """
    try:
        return Path(explicit or os.environ.get("EASY_MEMORY_HOME") or "~/.easy-memory").expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        raise EmemError("E_CONFIG") from None


def managed_path(home: Path, relative: str) -> Path:
    """
    拒绝受管路径中的符号链接，避免读写跳到其他数据或 Home 外。

    @param home 已解析的运行根。
    @param relative 程序定义的相对路径。
    @return 受管文件或目录路径。
    @throws EmemError 路径越界或包含符号链接。
    """
    parts = Path(relative).parts
    if any(part in {"..", "/"} for part in parts):
        raise EmemError("E_STORAGE")
    path = home
    for part in parts:
        path /= part
        if path.is_symlink():
            raise EmemError("E_STORAGE")
    return path


def template() -> bytes:
    """
    从包资源读取唯一的默认配置模板。

    @return UTF-8 TOML 字节。
    """
    return files("easy_memory").joinpath("defaults.toml").read_bytes()


def _merge(defaults: dict, custom: dict, section: str = "") -> dict:
    """
    补齐可省略键并检查每个字段的精确类型，extra_body 单独审查。

    @param defaults 默认配置表。
    @param custom 用户给定的配置表。
    @param section 当前固定表名，用于定位配置错误。
    @return 完整的配置表。
    @throws EmemError 配置缺乏约定的类型或包含非支持字段。
    """
    if set(custom) - set(defaults):
        raise EmemError("E_CONFIG", section=section or "root")
    result = defaults.copy()
    for key, value in custom.items():
        standard = defaults[key]
        if type(value) is not type(standard):
            raise EmemError("E_CONFIG", field=section + key)
        if isinstance(value, dict) and key != "extra_body":
            value = _merge(standard, value, section + key + ".")
        if isinstance(value, list) and any(type(item) is not str or not item.strip() for item in value):
            raise EmemError("E_CONFIG", field=section + key)
        if isinstance(value, str) and "\x00" in value:
            raise EmemError("E_CONFIG", field=section + key)
        result[key] = value
    return result


def validate_extra_body(value: dict) -> None:
    """
    校验兼容参数，拒绝覆盖请求控制字段及嵌套明文认证字段。

    @param value 已识别的兼容参数对象。
    @return 无。
    @throws EmemError 含受保护键或非标准 JSON。
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if any(k.casefold().replace("-", "_") in RESERVED_BODY_KEYS for k in item):
                raise EmemError("E_CONFIG", field="distill.openai_compatible.extra_body")
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise EmemError("E_CONFIG", field="distill.openai_compatible.extra_body") from None


def validate_config(home: Path, raw: dict) -> Config:
    """
    校验字段范围、供应商类型和可解析时区，不探测网络或密钥。

    @param home 选择的运行根目录。
    @param raw TOML 解析结果。
    @return 完整配置及展示时区。
    @throws EmemError 任何非法配置。
    """
    raw = raw.copy()
    deprecated = []
    for section, keys in DEPRECATED_KEYS.items():
        if type(raw.get(section)) is dict:
            table = raw[section]
            deprecated.extend(f"{section}.{key}" for key in keys & table.keys())
            raw[section] = {key: value for key, value in table.items() if key not in keys}

    values = _merge(tomllib.loads(template().decode()), raw)
    source, distill, budget = values["source"], values["distill"], values["budget"]
    for table_name in ("source", "distill", "budget", "render", "schedule"):
        for key, value in values[table_name].items():
            if type(value) is not int:
                continue
            minimum = 0 if table_name == "budget" and key not in {"failure_threshold", "cooldown_seconds"} else 1
            if not minimum <= value <= 1_000_000_000_000:
                raise EmemError("E_CONFIG", field=f"{table_name}.{key}")
    if source["adapter"] != "t3_sqlite" or not source["path"] or not source["local_roots"]:
        raise EmemError("E_CONFIG", section="source")
    if not 2 <= source["minimum_stable_observations"] <= 100 or source["batch_size"] > 1000:
        raise EmemError("E_CONFIG", section="source")
    if source["busy_timeout_ms"] > 5000:
        raise EmemError("E_CONFIG", field="source.busy_timeout_ms")
    for pattern in source["ignore_projects"]:
        prefix, separator, body = pattern.partition(":")
        if separator and (prefix not in {"id", "name", "path"} or not body):
            raise EmemError("E_CONFIG", field="source.ignore_projects")
    if distill["provider"] not in PROVIDERS or not (distill["max_evidence"] <= 12 and distill["max_candidates"] <= 20):
        raise EmemError("E_CONFIG", section="distill")
    if distill["timeout_seconds"] > 600 or distill["max_response_bytes"] > 16_777_216:
        raise EmemError("E_CONFIG", section="distill")
    qoder = distill["qoder_cli"]
    if not qoder["executable"].strip() or set(qoder["setting_sources"]) - {"user", "project", "local"}:
        raise EmemError("E_CONFIG", section="distill.qoder_cli")
    openai = distill["openai_compatible"]
    if openai["api_key_env"] and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", openai["api_key_env"]):
        raise EmemError("E_CONFIG", field="distill.openai_compatible.api_key_env")
    if openai["output_limit_field"] not in {"max_tokens", "max_completion_tokens"}:
        raise EmemError("E_CONFIG", field="distill.openai_compatible.output_limit_field")
    validate_extra_body(openai["extra_body"])
    if budget["failure_threshold"] > 100:
        raise EmemError("E_CONFIG", field="budget.failure_threshold")
    if values["general"]["log_level"] not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise EmemError("E_CONFIG", field="general.log_level")
    timezone = values["general"]["timezone"]
    try:
        tz = None if timezone == "local" else ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise EmemError("E_CONFIG", field="general.timezone") from None
    return Config(home, **values, tz=tz, deprecated_keys=tuple(sorted(deprecated)))


def load_config(home: Path) -> Config:
    """
    只读加载指定 Home 的 TOML，错误不回显输入文本。

    @param home 选择的运行根。
    @return 校验完成的配置。
    @throws EmemError 配置缺失、无法读取或不合法。
    """
    try:
        with managed_path(home, "config.toml").open("rb") as source:
            raw = tomllib.load(source)
    except FileNotFoundError:
        raise EmemError("E_NOT_INITIALIZED") from None
    except (OSError, ValueError):
        raise EmemError("E_CONFIG") from None
    return validate_config(home, raw)


def init_home(home: Path) -> bool:
    """
    准备目录及默认配置，不覆盖现存配置或修改既有权限。

    @param home 规范化后的运行根。
    @return 本次是否创建配置。
    @throws EmemError 无法安全初始化目录。
    """
    try:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in DIRS:
            managed_path(home, name).mkdir(mode=0o700, parents=True, exist_ok=True)
        path = managed_path(home, "config.toml")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as config:
            config.write(template())
        return True
    except OSError:
        raise EmemError("E_STORAGE") from None


def _same_directory(left: Path, right: Path) -> bool:
    """
    比较目录身份；不存在的历史根仍可按完全相同的路径匹配。

    @param left 项目根或其一个祖先目录。
    @param right 配置解析出的固定路径。
    @return 路径相同或当前指向同一个文件系统对象。
    """
    try:
        return left == right or left.samefile(right)
    except OSError:
        return False


def _case_insensitive(prefix: Path, target: Path) -> bool:
    """
    从匹配路径上读取同卷目录的大小写别名，不创建探测文件。

    @param prefix 已识别的固定目录前缀。
    @param target 待匹配的项目根。
    @return 同卷目录查找已证实不区分大小写。
    """
    try:
        device = prefix.stat().st_dev
        for directory in (target, *target.parents):
            alternate = directory.name.swapcase()
            # 目录名由父卷查找，挂载边界上的名字不能用来判断子卷语义。
            if (alternate != directory.name and directory.stat().st_dev == device
                    and directory.parent.stat().st_dev == device):
                return _same_directory(directory, directory.with_name(alternate))
    except OSError:
        pass
    return False


def normalize_project_name(name: str) -> str:
    """
    按持久展示名的规则清洗和裁剪项目名，不为缺失名称填充占位值。

    @param name 来源原名或已登记的项目名称。
    @return 最多 256 个 UTF-8 字节的单行名称，可以为空。
    """
    return clip_bytes(sanitize_text(name).text.replace("\n", " "), 256)


def project_ignored(patterns: list[str], external_id: str, name: str, root: Path | str | None) -> bool:
    """
    匹配精确 ID、原名与等价展示名或本机目录身份；路径 glob 遵循所在卷的大小写语义。

    @param patterns 已验证的忽略规则。
    @param external_id 来源项目 ID。
    @param name 项目名称。
    @param root 已解析的路径；未确认的根可以为空。
    @return 是否应排除该项目。
    """
    names = None
    for pattern in patterns:
        mode, sep, value = pattern.partition(":")
        if (value if sep else pattern) == external_id and (not sep or mode == "id"):
            return True
        if not sep or mode == "name":
            label = value if sep else pattern
            if label == name:
                return True
            if names is None:
                names = {name, normalize_project_name(name)} - {""}
            if names.intersection((label, normalize_project_name(label))):
                return True
            continue
        if mode != "path" or root is None:
            continue
        try:
            parts = Path(value).expanduser().parts
            wildcard = next((i for i, part in enumerate(parts) if any(c in part for c in "*?[")), len(parts))
            prefix = Path(*parts[:wildcard]).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        target = Path(root)
        matched = next((p for p in (target, *target.parents) if _same_directory(p, prefix)), None)
        if matched is None:
            continue
        if wildcard == len(parts):
            return True
        if matched != target:
            suffix, mask = target.relative_to(matched).as_posix(), "/".join(parts[wildcard:])
            if (fnmatch.fnmatchcase(suffix, mask)
                    or (fnmatch.fnmatchcase(suffix.casefold(), mask.casefold()) and _case_insensitive(prefix, target))):
                return True
    return False
