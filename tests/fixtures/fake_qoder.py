"""
模拟可执行 Qoder 进程，实际验证 stdin、argv、空 cwd 和进程组。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    """
    产生可控文档、指定模型故障或挂起，不连接任何服务。

    @return 伪供应商进程的退出码。
    @throws OSError 无法写入本轮隔离的请求捕获文件。
    """
    mode = os.environ["EMEM_FIXTURE_MODE"]
    report = Path(os.environ["EMEM_FIXTURE_REPORT"])
    out = json.loads(sys.stdin.read())
    report.write_text(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "files": os.listdir(), "stdin": out}))
    if mode == "raw":
        sys.stdout.write(os.environ["EMEM_FIXTURE_RESPONSE"])
        return 0
    value = {"facts": []}
    if out["schema"] == 2:
        brief = dict.fromkeys(("position", "architecture", "deliverables", "open_items"), "可核实的合成正文")
        if out["scope"] == "global":
            brief = {"preferences": "\n".join(f["text"] for f in out["facts"]) or "暂无可核实记录。", "workstreams": [
                {"project": p["project"], "summary": "合成项目主线"} for p in out["projects"]]}
        value = {"retirements": [], "brief": brief}
    success = {"type": "result", "subtype": "success", "is_error": False,
               "result": json.dumps(value), "usage": {"input_tokens": 30, "output_tokens": 2}}
    if mode == "large-project":
        brief = value["brief"]
        brief["position"] = ""
        extra = 20000 - len(json.dumps(brief, ensure_ascii=False, separators=(",", ":")).encode())
        brief["position"] = "核" * (extra // 3) + "x" * (extra % 3)
        success["result"] = json.dumps(value)
    elif mode == "fence-in-envelope":
        success["result"] = "  ```JSON\r\n" + json.dumps(value) + "\r\n```\n"
    elif mode == "no-usage":
        del success["usage"]
        success["result"] = value
    elif mode == "duplicate" or mode == "duplicate-in-envelope":
        invalid = '{"brief":{"type":"合成字段"},"brief":{},"retirements":[]}'
        if mode == "duplicate":
            print(invalid)
            return 0
        success["result"] = invalid
    elif mode == "broken-stream":
        print('{"type":"system"}\n{"type":"result"')
        return 0
    elif mode == "error":
        success["is_error"] = True
    elif mode == "terminal":
        success["stop_reason"] = "max_tokens"
    elif mode == "exit" or (mode.startswith("exit-model:") and "--model" in sys.argv
                            and sys.argv[sys.argv.index("--model") + 1] == mode.split(":", 1)[1]):
        print(json.dumps(success))
        return 9
    elif mode == "overflow":
        sys.stdout.write("a" * 3000)
        sys.stderr.write("b" * 3000)
        return 0
    elif mode == "timeout":
        marker = report.with_name("terminated")
        ready = report.with_name("child-ready")
        code = ("import signal,sys,time; from pathlib import Path; "
                "p=Path(sys.argv[1]); signal.signal(signal.SIGTERM,lambda *_: (p.touch(),sys.exit(0))); "
                "Path(sys.argv[2]).touch(); time.sleep(30)")
        with subprocess.Popen([sys.executable, "-I", "-B", "-c", code, str(marker), str(ready)]) as child:
            def finish(signum, frame):
                """
                等伪子进程收到组信号并回收后退出。

                @param signum 信号编号。
                @param frame 被打断的帧。
                @return 无，该处理器退出进程。
                """
                child.wait(timeout=1)
                raise SystemExit(0)

            signal.signal(signal.SIGTERM, finish)
            child.wait(timeout=30)
        return 0
    elif mode == "pure":
        print(json.dumps(value))
        return 0
    elif mode == "fence":
        print("```json\n" + json.dumps(value) + "\n```")
        return 0
    elif mode == "json-lines":
        print('{"type":"system"}')
    print(json.dumps(success))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
