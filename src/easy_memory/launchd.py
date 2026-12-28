"""
生成及显式安装用户级 LaunchAgent；不装载服务、不复制认证变量。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import os
import plistlib
import shutil
import sys
from pathlib import Path

from .config import Config, managed_path
from .errors import EmemError
from .util import atomic_write

LABEL = "io.easy-memory.sync"


def resolve_executable() -> tuple[list[str], dict[str, str]]:
    """
    优先选择已安装的 emem，否则生成绝对 Python 的模块入口。

    @return 绝对程序参数及必要的源码模块搜索路径；不复制进程环境。
    @throws EmemError Python 入口不可运行。
    """
    installed = shutil.which("emem")
    if installed:
        return [str(Path(installed).resolve())], {}
    path = Path(sys.executable).resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise EmemError("E_LAUNCHD")
    package_root = Path(__file__).resolve().parents[1]
    return [str(path), "-B", "-m", "easy_memory"], {"PYTHONPATH": str(package_root)}


def launch_directory() -> Path:
    """
    返回当前用户的标准 LaunchAgent 安装位置，不探测或创建它。

    @return 用户级路径；测试可隔离 HOME 或显式注入。
    """
    return Path.home() / "Library" / "LaunchAgents"


def build_plist(config: Config, executable: Path | None = None) -> bytes:
    """
    构造可独立解析的 XML plist，不修改本机调度配置。

    @param config 当前已初始化的运行配置。
    @param executable 可选注入的绝对入口。
    @return plistlib 生成的 UTF-8 XML。
    @throws EmemError 程序或受管日志路径不合法。
    """
    if executable is None:
        args, environment = resolve_executable()
    else:
        if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
            raise EmemError("E_LAUNCHD")
        args, environment = [str(executable)], {}
    plist = {
        "Label": LABEL,
        "ProgramArguments": [*args, "--home", str(config.home), "sync"],
        "StartInterval": config.schedule["interval_seconds"],
        "RunAtLoad": True,
        "WorkingDirectory": str(config.home),
        "StandardOutPath": str(managed_path(config.home, "logs/launchd.stdout.log")),
        "StandardErrorPath": str(managed_path(config.home, "logs/launchd.stderr.log")),
    }
    if environment:
        plist["EnvironmentVariables"] = environment
    return plistlib.dumps(plist, fmt=plistlib.FMT_XML)


def install_launchd(config: Config, *, apply: bool = False, directory: Path | None = None,
                    executable: Path | None = None) -> bytes | dict:
    """
    默认返回 plist；只有应用模式写入目标，并且永不调用 launchctl。

    @param config 当前记忆配置。
    @param apply 是否显式写入用户级目标。
    @param directory 测试或嵌入调用的目标目录覆盖。
    @param executable 测试或外部管理明确选定的绝对入口。
    @return 预览 XML，或已写入路径及未装载状态。
    @throws EmemError 生成或安全保存失败。
    """
    content = build_plist(config, executable)
    if not apply:
        return content
    if sys.platform != "darwin" and directory is None:
        raise EmemError("E_LAUNCHD")
    target = (directory or launch_directory()).absolute()
    try:
        if target.resolve() != target:
            raise EmemError("E_LAUNCHD")
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = managed_path(target, LABEL + ".plist")
        atomic_write(path, content)
    except (OSError, EmemError):
        raise EmemError("E_LAUNCHD") from None
    return {"path": str(path), "loaded": False}
