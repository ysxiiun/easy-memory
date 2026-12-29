"""
受约束的 OpenAI Chat Completions HTTP 适配器。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import os
import signal
import socket
import threading
import time
from contextlib import contextmanager
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..errors import EmemError
from ..models import CompactPacket, Limits
from ..util import canonical_json
from ..validation import load_strict_json, validate_usage
from .base import Packet, ProviderError, ProviderResponse, system_prompt

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def build_endpoint(base_url: str) -> str:
    """
    保留版本前缀拼接 Chat Completions，拒绝 URL 内凭证和不安全远端协议。

    @param base_url 供应商配置的基础地址。
    @return 唯一允许请求的端点。
    @throws ProviderError URL 缺失、非法或远端未使用 HTTPS。
    """
    try:
        url = urlsplit(base_url)
        if (url.scheme not in {"https", "http"} or not url.hostname or url.username is not None or
                url.password is not None or "?" in base_url or "#" in base_url or "\\" in base_url or
                any(c.isspace() or ord(c) < 32 for c in base_url) or url.port == 0 or url.netloc.endswith(":")):
            raise ValueError
        if url.scheme == "http" and url.hostname not in LOOPBACK:
            raise ValueError
        return urlunsplit((url.scheme, url.netloc, url.path.rstrip("/") + "/chat/completions", "", ""))
    except ValueError:
        raise ProviderError("E_PROVIDER_CONFIG", sent=False) from None


def build_request(settings: dict, packet: Packet, limits: Limits) -> bytes:
    """
    序列化非流式、禁工具且有固定输出上限的请求正文。

    @param settings 已验证的兼容参数。
    @param packet 脱敏证据包。
    @param limits 输出 token 上限。
    @return 可直接作为请求内容的 UTF-8 字节。
    """
    body = {
        **settings["extra_body"], "model": settings["model"], "stream": False,
        settings["output_limit_field"]: limits.max_output_tokens,
        "messages": [{"role": "system", "content": system_prompt(packet)},
                     {"role": "user", "content": canonical_json(packet.payload())}],
    }
    return canonical_json(body).encode()


class NoRedirectHandler(HTTPRedirectHandler):

    """
    不允许 urllib 重定向携带 Authorization 的原请求。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """
        将重定向作为失败，不构造第二条请求。

        @param req 原请求。
        @param fp 响应读取句柄。
        @param code HTTP 状态码。
        @param msg HTTP 消息，不输出。
        @param headers 原响应头。
        @param newurl 不访问的跳转地址。
        @return None 表示拒绝继续。
        """
        return None


def parse_chat_completion(raw: bytes, model: str, *, compact: bool = False) -> ProviderResponse:
    """
    解码单个完整的助手结果及可确认用量，拒绝工具输出、拒答和截断。

    @param raw 限长响应字节。
    @param model 已选择的模型。
    @param compact 是否将纯文本候选交给 Stage 2 校验并保留已确认用量。
    @return 原始候选和适配的使用统计。
    @throws ProviderError 响应编码、信封或正文无效。
    """
    usage = None
    try:
        packet = load_strict_json(raw.decode("utf-8"))
        choices = packet.get("choices") if type(packet) is dict and not packet.get("error") else None
        if type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict:
            raise ValueError
        choice = choices[0]
        usage = validate_usage(packet.get("usage"), "prompt_tokens", "completion_tokens")
        message, finish = choice.get("message"), choice.get("finish_reason")
        if (type(message) is not dict or message.get("role", "assistant") != "assistant" or
                message.get("tool_calls") or message.get("function_call") or message.get("refusal") or
                finish not in (None, "stop", "end_turn") or type(message.get("content")) is not str or
                not compact and not message["content"].strip()):
            raise ValueError
        return ProviderResponse(message["content"], "openai_compatible", model, usage, finish)
    except (UnicodeError, EmemError, ValueError):
        raise ProviderError("E_PROVIDER_RESPONSE", usage=usage if compact else None) from None


def _interrupt(signum, frame):
    """
    中断主线程内超期的 DNS、TLS 或 HTTP 读取。

    @param signum 定时器信号。
    @param frame 被中断的栈帧。
    @return 无，该处理器总是抛错。
    @throws TimeoutError 超出请求总时限。
    """
    raise TimeoutError


@contextmanager
def _deadline(seconds: float):
    """
    在 POSIX CLI 主线程保护总耗时，不覆盖宿主已有计时器。

    @param seconds 最大请求秒数。
    @return 单调时钟截止值及其作用域。
    """
    use_timer = (hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread()
                 and signal.getitimer(signal.ITIMER_REAL) == (0, 0))
    if use_timer:
        old_handler = signal.signal(signal.SIGALRM, _interrupt)
        signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield time.monotonic() + seconds
    finally:
        if use_timer:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)


class OpenAICompatibleDistiller:

    """
    仅向配置端点发一次非流式请求，密钥只在运行时进入认证头。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    name = "openai_compatible"

    def __init__(self, settings: dict):
        """
        保存已验证的供应商设置，初始化不探测模型。

        @param settings 兼容 API 设置。
        @return 无。
        """
        self.settings = settings
        self.model = settings["model"]

    def endpoint(self) -> str:
        """
        提前验证模型名和端点格式，不发请求。

        @return 规范后的端点。
        @throws ProviderError 供应商配置缺失或不安全。
        """
        if not self.model.strip():
            raise ProviderError("E_PROVIDER_CONFIG", sent=False)
        return build_endpoint(self.settings["base_url"])

    def key(self, endpoint: str) -> str:
        """
        只读取已选定的环境变量，不保存、不打印和不探测凭证。

        @param endpoint 已验证的调用地址。
        @return 原始密钥；明确匿名的 loopback 可返回空字符串。
        @throws ProviderError 密钥缺失或不能用于 HTTP 认证头。
        """
        name = self.settings["api_key_env"]
        value = os.environ.get(name, "") if name else ""
        if (not value and (name or urlsplit(endpoint).hostname not in LOOPBACK)) or (
                value and any(not 32 < ord(ch) < 127 for ch in value)):
            raise ProviderError("E_PROVIDER_KEY_MISSING", sent=False)
        return value

    def request_units(self, packet: Packet, limits: Limits) -> int:
        """
        计量完整序列化请求正文用于预算预占。

        @param packet 本轮证据包。
        @param limits 本轮输出和输入限制。
        @return UTF-8 字节数，不含认证头。
        """
        return len(build_request(self.settings, packet, limits))

    def generate(self, packet: Packet, limits: Limits) -> ProviderResponse:
        """
        限时读取有界 JSON，不重定向、重试或读取未配置的代理。

        @param packet 实际可外发的脱敏证据。
        @param limits 本次请求硬限制。
        @return 合法响应及可选用量。
        @throws ProviderError 配置、网络与协议失败的稳定分类。
        """
        endpoint = self.endpoint()
        key = self.key(endpoint)
        body = build_request(self.settings, packet, limits)
        if len(body) > limits.max_input_tokens:
            raise ProviderError("E_PROVIDER_INPUT_LIMIT", sent=False)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = Request(endpoint, data=body, method="POST", headers=headers)
        opener = build_opener(ProxyHandler({}), NoRedirectHandler())
        try:
            chunks = bytearray()
            with _deadline(limits.timeout_seconds) as cutoff:
                with opener.open(request, timeout=limits.timeout_seconds) as response:
                    while len(chunks) <= limits.max_response_bytes:
                        if time.monotonic() >= cutoff:
                            raise TimeoutError
                        part = response.read1(min(8192, limits.max_response_bytes + 1 - len(chunks)))
                        if not part:
                            if response.length:
                                raise ProviderError("E_PROVIDER_RESPONSE")
                            break
                        chunks.extend(part)
            if len(chunks) > limits.max_response_bytes:
                raise ProviderError("E_PROVIDER_OUTPUT_LIMIT")
            return parse_chat_completion(chunks, self.model, compact=isinstance(packet, CompactPacket))
        except HTTPError as exc:
            code = exc.code
            exc.close()
            reason = ("E_PROVIDER_AUTH" if code in (401, 403) else "E_PROVIDER_RATE_LIMIT" if code == 429
                      else "E_PROVIDER_REDIRECT" if 300 <= code < 400 else "E_PROVIDER_HTTP")
            raise ProviderError(reason) from None
        except URLError as exc:
            raise ProviderError("E_PROVIDER_TIMEOUT" if isinstance(exc.reason, socket.timeout)
                                else "E_PROVIDER_TRANSPORT") from None
        except TimeoutError:
            raise ProviderError("E_PROVIDER_TIMEOUT") from None
        except HTTPException:
            raise ProviderError("E_PROVIDER_RESPONSE") from None
        except (OSError, ValueError):
            raise ProviderError("E_PROVIDER_TRANSPORT") from None
