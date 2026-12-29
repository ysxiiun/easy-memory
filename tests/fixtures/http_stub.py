"""
仅监听 loopback 的伪 Chat Completions 服务；所有请求由测试核验。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SUCCESS = b'{"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"{\\"facts\\":[]}"}}],"usage":{"prompt_tokens":42,"completion_tokens":7}}'


class HTTPStub:

    """
    记录有界的本地 HTTP 请求，可以按次构造错误或挂起请求。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def __init__(self):
        """
        初始化空请求记录和可控响应。

        @return 无。
        """
        self.requests = []
        self.status = 200
        self.body = SUCCESS
        self.respond = None
        self.declared_length = None
        self.chunked = False
        self.received = threading.Event()
        self.hold = False
        self.release = threading.Event()

    def __enter__(self):
        """
        在动态分配的 loopback 端口启动伪服务。

        @return 已启动的伪服务实例。
        """
        stub = self

        class Handler(BaseHTTPRequestHandler):

            """
            只接收测试 fixture 发来的合成请求，不输出普通访问日志。

            @since 2026-12-28
            @author Easy Coding With Qoder
            """

            def do_POST(self):
                """
                在响应或故障前记录方法、路径、认证头和 JSON 正文。

                @return 无。
                """
                payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                stub.requests.append((self.command, self.path, dict(self.headers), payload))
                stub.received.set()
                if stub.hold:
                    stub.release.wait(timeout=5)
                body = stub.body if stub.respond is None else stub.respond(payload)
                with suppress(OSError):
                    self.send_response(stub.status)
                    self.send_header("Content-Type", "application/json")
                    if stub.chunked:
                        self.send_header("Transfer-Encoding", "chunked")
                    else:
                        length = len(body) if stub.declared_length is None else stub.declared_length
                        self.send_header("Content-Length", str(length))
                    if 300 <= stub.status < 400:
                        self.send_header("Location", stub.base + "/never-follow")
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, format, *args):
                """
                不记录 fixture 的访问日志或认证信息。

                @param format HTTPServer 的原始格式串。
                @param args 访问细节。
                @return 无。
                """
                return None

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        self.worker.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        """
        释放被挂起的处理器并关闭本次 loopback socket。

        @param exc_type 上下文异常类型。
        @param exc 异常对象。
        @param traceback 异常回溯。
        @return None，不吞掉测试异常。
        """
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=2)
