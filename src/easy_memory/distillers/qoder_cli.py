"""
Qoder 无头蒸馏：隔离工作目录、有限管道和多层结果校验。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path

from ..errors import EmemError
from ..models import CompactPacket, Limits
from ..util import canonical_json
from ..validation import WRAPPER, load_strict_json, validate_usage
from .base import Packet, ProviderError, ProviderResponse, system_prompt

SUCCESS_REASONS = (None, "", "stop", "end_turn", "stop_sequence", "completed", "success", "complete")
REASON_KEYS = ("terminal_reason", "finish_reason", "stop_reason")
TRANSPORT_KEYS = {"type", "is_error", "truncated", "error", "errors", *REASON_KEYS}
CANDIDATE_KEYS = {"facts", "retirements", "brief"}
JSON_STRUCTURE = re.compile(r'"(?:[^"\\]|\\.)*+(?:"|\\?\Z)|[\[\]{}]', re.DOTALL)
JSON_COLON = re.compile(r"[ \t\r\n]*:[ \t\r\n]*")
JSON_DECODER = json.JSONDecoder()


def build_argv(executable: str, workspace: Path, settings: dict, limits: Limits,
               packet: Packet | None = None) -> list[str]:
    """
    保持所有无头保护选项为独立 argv 项，不执行 shell 或传入证据文本。

    @param executable 已验证的绝对可执行路径。
    @param workspace 本次新建的空工作目录。
    @param settings 适配器设置。
    @param limits 输出上限。
    @param packet 输入协议，仅用于选择固定系统指令。
    @return 用于 Popen 的参数列表。
    """
    goal = settings["system_prompt"] if not isinstance(packet, CompactPacket) else ""
    prompt = system_prompt(packet) + ("\nOptional goal: " + goal if goal else "")
    argv = [executable, "-p", "--no-session-persistence", "--tools", "", "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}', "--thinking", "disabled", "--max-output-tokens",
            str(limits.max_output_tokens), "--max-model-request-retries", "0", "--cwd", str(workspace),
            "--setting-sources", ",".join(settings["setting_sources"]), "--system-prompt", prompt, "-o", "json"]
    return argv + (["--model", settings["model"]] if settings["model"] else [])


def terminate_process_group(proc: subprocess.Popen) -> None:
    """
    只终止本次独立进程组，限时等待后回收首进程及残留子进程。

    @param proc 通过 start_new_session 创建的供应商进程。
    @return 无。
    """
    with suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2)
    with suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def run_bounded(argv: list[str], cwd: Path, data: bytes, limits: Limits) -> bytes:
    """
    同步限时写入 stdin 并限制 stdout/stderr 总字节数，错误不回显内容。

    @param argv 已构造的无头参数。
    @param cwd 空隔离目录。
    @param data 脱敏 UTF-8 证据包。
    @param limits 响应长度和总时限。
    @return 正常退出进程的 stdout 原始字节。
    @throws ProviderError 启动失败、超时、超量或进程非零退出。
    """
    deadline = time.monotonic() + limits.timeout_seconds
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, shell=False)
    except OSError:
        raise ProviderError("E_PROVIDER_EXECUTABLE", sent=False) from None
    stdout = bytearray()
    consumed = 0
    pending = memoryview(data)
    with proc, selectors.DefaultSelector() as selected:
        try:
            for pipe, event in ((proc.stdin, selectors.EVENT_WRITE), (proc.stdout, selectors.EVENT_READ),
                                (proc.stderr, selectors.EVENT_READ)):
                os.set_blocking(pipe.fileno(), False)
                selected.register(pipe, event)
            while selected.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProviderError("E_PROVIDER_TIMEOUT")
                for key, event in selected.select(timeout=remaining):
                    pipe = key.fileobj
                    if event == selectors.EVENT_WRITE:
                        try:
                            pending = pending[os.write(key.fd, pending[:8192]):]
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            pending = pending[len(pending):]
                        if not pending:
                            selected.unregister(pipe)
                            pipe.close()
                        continue
                    try:
                        part = os.read(key.fd, min(8192, limits.max_response_bytes + 1 - consumed))
                    except BlockingIOError:
                        continue
                    if not part:
                        selected.unregister(pipe)
                        pipe.close()
                        continue
                    consumed += len(part)
                    if consumed > limits.max_response_bytes:
                        raise ProviderError("E_PROVIDER_OUTPUT_LIMIT")
                    if pipe is proc.stdout:
                        stdout.extend(part)
            if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise ProviderError("E_PROVIDER_EXIT")
        except subprocess.TimeoutExpired:
            terminate_process_group(proc)
            raise ProviderError("E_PROVIDER_TIMEOUT") from None
        except BaseException:
            terminate_process_group(proc)
            raise
    return bytes(stdout)


def _transport_failed(value: dict) -> bool:
    """
    统一判断裸对象和结果信封中的失败标志；运输布尔字段只允许缺省或显式 False。

    @param value 响应根字段，可只包含一个用于识别的字段。
    @return 是否报告失败、含非法布尔标志或以非成功原因终止。
    """
    return (value.get("type") == "error" or "error_code" in value
            or value.get("is_error", False) is not False or value.get("truncated", False) is not False
            or bool(value.get("error") or value.get("errors"))
            or any(value.get(key) not in SUCCESS_REASONS for key in REASON_KEYS))


def _looks_like_transport(text: str) -> bool:
    """
    严格解析失败后识别根字段，不依赖键前逗号，也不采纳任何子文档。

    @param text 不含外层围栏的待分流原文。
    @return 是否可识别为明确信封、失败响应或含类型的运输事件。
    """
    depth = 0
    is_object = False
    keys: set[str] = set()
    for token in JSON_STRUCTURE.finditer(text):
        part = token[0]
        if part in ("{", "["):
            if depth == 0:
                if "type" in keys and not keys & CANDIDATE_KEYS:
                    return True
                keys.clear()
                is_object = part == "{"
            depth += 1
        elif part in ("}", "]"):
            depth = max(0, depth - 1)
        elif is_object and depth == 1:
            before = token.start() - 1
            while text[before].isspace():
                before -= 1
            previous = text[before]
            colon = JSON_COLON.match(text, token.end())
            # 缺冒号时只保留位于明确成员起点的截断键；冒号后的字符串是值。
            if previous == ":" or (not colon and previous not in "{,"):
                continue
            with suppress(ValueError, RecursionError):
                key = JSON_DECODER.decode(part)
                keys.add(key)
                if not colon:
                    continue
                if key == "error_code":
                    return True
                if key in TRANSPORT_KEYS:
                    value, _ = JSON_DECODER.raw_decode(text, colon.end())
                    if (key == "type" and value == "result") or _transport_failed({key: value}):
                        return True
    return "type" in keys and not keys & CANDIDATE_KEYS


def _load_event_result(text: str) -> dict:
    """
    严格解析所有事件行，只接受位于末尾的唯一结果信封。

    @param text 已确定为运输响应的完整、无围栏文本。
    @return 最终结果信封，不解释信封里的候选。
    @throws ProviderError 任一行破损、夹有裸候选、缺少唯一终止结果或报告失败。
    """
    try:
        rows = [load_strict_json(line) for line in text.split("\n") if line.strip()]
    except EmemError:
        raise ProviderError("E_PROVIDER_RESPONSE") from None
    if (len(rows) < 2 or any(type(row) is not dict or type(row.get("type")) is not str for row in rows)
            or rows[-1]["type"] != "result"
            or any(row["type"] == "result" or _transport_failed(row) or row.keys() & CANDIDATE_KEYS for row in rows[:-1])):
        raise ProviderError("E_PROVIDER_RESPONSE")
    return rows[-1]


def parse_result(raw: bytes, model: str) -> ProviderResponse:
    """
    区分候选文档与运输响应；仅从严格解析的信封提取可确认用量。

    @param raw 已限制长度的 stdout 字节。
    @param model 配置模型名，可以为空。
    @return 交给统一候选校验器的原始候选与用量。
    @throws ProviderError 响应编码、运输信封或事件流不合约。
    """
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeError:
        raise ProviderError("E_PROVIDER_RESPONSE") from None

    try:
        value = load_strict_json(text, fenced=True)
    except EmemError:
        fence = WRAPPER.fullmatch(text)
        if _looks_like_transport(fence[1] if fence else text):
            if fence:
                raise ProviderError("E_PROVIDER_RESPONSE") from None
            value = _load_event_result(text)
        elif fence or text.startswith(("{", "```")):
            return ProviderResponse(text, "qoder_cli", model)
        else:
            raise ProviderError("E_PROVIDER_RESPONSE") from None

    if type(value) is not dict:
        return ProviderResponse(text if type(value) is str else value, "qoder_cli", model)

    envelope = value.get("type") == "result"
    usage = validate_usage(value.get("usage"), "input_tokens", "output_tokens") if envelope else None
    if _transport_failed(value) or (
        envelope and (value.get("subtype") != "success" or value.get("is_error") is not False or "result" not in value)
    ):
        raise ProviderError("E_PROVIDER_ENVELOPE" if envelope else "E_PROVIDER_RESPONSE", usage=usage)
    if envelope:
        return ProviderResponse(value["result"], "qoder_cli", model, usage, value.get("stop_reason"))
    if "type" in value and not value.keys() & CANDIDATE_KEYS:
        raise ProviderError("E_PROVIDER_RESPONSE")
    return ProviderResponse(value, "qoder_cli", model)


class QoderCliDistiller:

    """
    用 stdin 发送已授权证据，不把提示写入普通文件或会话历史。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    name = "qoder_cli"

    def __init__(self, settings: dict, run_dir: Path):
        """
        绑定供应商配置与受管运行目录，不启动真实进程。

        @param settings 已验证的 Qoder 配置。
        @param run_dir 临时空工作目录的父目录。
        @return 无。
        """
        self.settings = settings
        self.model = settings["model"]
        self.run_dir = run_dir

    def executable(self) -> str:
        """
        用 PATH 或显式路径验证程序存在且可执行。

        @return 解析后的绝对可执行文件路径。
        @throws ProviderError 不存在或不允许相对可执行路径。
        """
        name = os.path.expanduser(self.settings["executable"])
        path = shutil.which(name) if "/" not in name or os.path.isabs(name) else None
        if not path:
            raise ProviderError("E_PROVIDER_EXECUTABLE", sent=False)
        return str(Path(path).resolve())

    def request_units(self, packet: Packet, limits: Limits) -> int:
        """
        计量实际 stdin 和 system prompt 字节，不将证据正文放入 argv。

        @param packet 本轮候选输入。
        @param limits 当前输出限额。
        @return 供应商输入的保守大小。
        """
        argv = build_argv("qodercli", self.run_dir, self.settings, limits, packet)
        return len(canonical_json(packet.payload()).encode()) + len(argv[argv.index("--system-prompt") + 1].encode())

    def generate(self, packet: Packet, limits: Limits) -> ProviderResponse:
        """
        执行一次有界无头调用，成功和失败均清理空工作目录。

        @param packet 已授权且脱敏的证据包。
        @param limits 本次输入、输出、响应和超时上限。
        @return 校验过信封的原始候选响应。
        @throws ProviderError 输入超限、启动失败或响应不合约。
        """
        if self.request_units(packet, limits) > limits.max_input_tokens:
            raise ProviderError("E_PROVIDER_INPUT_LIMIT", sent=False)
        executable = self.executable()
        try:
            with tempfile.TemporaryDirectory(prefix="qoder-", dir=self.run_dir) as work:
                args = build_argv(executable, Path(work), self.settings, limits, packet)
                raw = run_bounded(args, Path(work), canonical_json(packet.payload()).encode(), limits)
        except OSError:
            raise ProviderError("E_PROVIDER_IO") from None
        return parse_result(raw, self.model)
