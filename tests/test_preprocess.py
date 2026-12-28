"""
验证秘密和模型内部结构不能进入证据、蒸馏或查询输出。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import base64
import json
import secrets

from easy_memory.distill import distill
from easy_memory.preprocess import build_packet, classify_sensitivity, extract_paths, sanitize_text
from easy_memory.render import render_all
from easy_memory.scan import scan
from tests.fixtures.http_stub import HTTPStub
from tests.support import AT, IsolatedTest


class PreprocessTest(IsolatedTest):

    """
    用运行时合成的哨兵验证多条独立泄漏路径。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_extract_paths_unwraps_markdown_file_targets(self):
        """
        Markdown 还原文件目标，只移除文件协议及明确的行号标记。

        @return 无。
        """
        cases = (
            ("见[火车票AI付-dev-spec.md](~/Documents/dev-spec/火车票AI付-dev-spec.md)。",
             {"~/Documents/dev-spec/火车票AI付-dev-spec.md"}),
            ("[核心](file:///repo/src/core.py#L10-L20)、[流程](src/flow.py:123-456)。",
             {"/repo/src/core.py", "src/flow.py"}),
            ("[核心](file:///repo/src/core.py#L10) 和 [边界](./src/edge.py:123)",
             {"/repo/src/core.py", "./src/edge.py"}),
            ("[原名](src/core.py(bak).txt) 和 [旧后缀](src/core.py:old) 和 [段落](src/core.py#L10-old)",
             {"src/core.py(bak).txt", "src/core.py:old", "src/core.py#L10-old"}),
            ("保留 src/[id](原版).tsx 和 src/[id](备份).tsx", {"src/[id](原版).tsx", "src/[id](备份).tsx"}),
            ("[网页](http://example.invalid/src/core.py)、[网页](https://example.invalid/src/core.py)、"
             "[线程](t3-thread://example/src/core.py)。", set()),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_paths(text), expected)

    def test_extract_paths_distinguishes_slash_prose_from_file_references(self):
        """
        过滤孤立斜杠和中文并列，但保留有明确路径结构的引用。

        @return 无。
        """
        prose = 'Codex（gpt-6.3-astra / high）、实付/实收、上午实际发布的提交/应用、`输入/输出`、"A / B" 和 `/`。'
        self.assertEqual(extract_paths(prose), set())
        examples = {"./输入/输出", "../付款/退款", "~/目录/文档", "/目录/文档", "目录/文档.md", "src/core.py"}
        self.assertEqual(extract_paths(prose + "、".join(sorted(examples))), examples)
        self.assertEqual(extract_paths("不能用 src / fake.py 替代"), {"src / fake.py"})

    def test_cleaning_structures_before_evidence(self):
        """
        清除推理、工具、附件、补丁、私钥、长编码、控制字符及绝对地址。

        @return 无。
        """
        marker = secrets.token_hex(13)
        encoded = base64.b64encode(secrets.token_bytes(90)).decode()
        begin = "-----BEGIN " + "PRIVATE KEY-----"
        end = "-----END " + "PRIVATE KEY-----"
        text = (f"发布前必须保留记录\x01\n<reasoning>{marker}</reasoning>\n"
                f"<tool_output>{marker}</tool_output>\ndiffStr:\n```diff\n{marker}\n```\n附件\n"
                f"attachments:\n```json\n{marker}\n```\n{begin}\n{marker}\n{end}\n"
                f"data:application/octet-stream;base64,{encoded}\n"
                f"Authorization: {'Bearer ' + marker}\n{self.ws.project}/src/example.py")
        clean = sanitize_text(text, home=self.ws.home, project=self.ws.project)
        self.assertTrue(clean.sensitive)
        for forbidden in (marker, encoded, "\x01", str(self.ws.project), begin):
            self.assertNotIn(forbidden, clean.text)
        self.assertIn("发布前必须保留记录", clean.text)
        self.assertIn("./src/example.py", clean.text)
        self.assertTrue(classify_sensitivity(clean.text))
        self.assertTrue(classify_sensitivity(None))

    def test_no_secret_persistence_or_outbound_for_sensitive_session(self):
        """
        敏感会话只保留安全语句、禁用外发，且输出和落库均无原始秘密。

        @return 无。
        """
        sentinel = secrets.token_hex(17)
        cfg, con = self.memory(distill={"provider": "qoder_cli", "external_projects": ["fixture-project"],
                                         "qoder_cli": {"executable": str(self.ws.root / "no-external-program")}})
        self.source().thread(text=f"发布前必须执行校验。\napi_key={sentinel}\n<attachment>{sentinel}</attachment>")
        scan(con, cfg, AT + 1_300_000)
        scan(con, cfg, AT + 1_300_001)
        rows = con.execute("SELECT x.seq,e.* FROM job_events x JOIN source_events e ON e.id=x.event_id ORDER BY x.seq").fetchall()
        packet_text = str(build_packet("p_fixture", rows, 4).payload())
        self.assertNotIn(sentinel, packet_text)
        self.assertTrue(any(classify_sensitivity(r["excerpt"]) for r in rows))
        result = distill(con, cfg, AT + 1_300_002)
        self.assertEqual(result["reasons"], {"sensitive_evidence": 1})
        self.assertEqual(result["provider_calls"], 0)
        self.assertEqual(result["facts_created"], 1)
        self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(0,)])
        self.assertNotIn(sentinel, str(self.ws.snapshot()))
        self.assertNotIn(sentinel.encode(), self.ws.call("status")[1])

    def test_credential_variants_and_multiline_tool_output_never_leave_memory(self):
        """
        已授权项目的安全对照正常发出；敏感摘录、事实与视图不保留哨兵。

        @return 无。
        """
        sentinel = secrets.token_hex(17)
        encoded = base64.b64encode(bytes(range(90))).decode()
        mime = base64.encodebytes(bytes(range(90))).decode()
        pem = base64.b64encode(bytes(range(91))).decode()
        pem_lines = tuple(pem[i:i + 64] for i in range(0, len(pem), 64))
        safe_path = "src/" + "module" * 14 + ".py"
        safe_url = "https://example.invalid/" + "section" * 14
        safe_control = f"发布检查的安全对照：请查看 {safe_path}，并读 {safe_url}。\npython3 -m unittest"
        fragments = (
            "必须配置api_key=" + sentinel,
            "必须配置 OPENAI_API_KEY=" + sentinel,
            "必须配置Authorization: Basic " + sentinel,
            '{"Authorization":"Basic ' + sentinel + '"}',
            "Cookie: fixture=" + sentinel,
            "```sh\nexport OPENAI_API_KEY=" + sentinel + "\n```",
            "必须配置 -H \"Authorization: " + "Bearer " + sentinel + '"',
            "必须检查附件" + encoded + "结束",
            *(f"必须配置 {name}={sentinel}" for name in (
                "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "AWS_ACCESS_KEY", "APP_PRIVATE_KEY",
                "SERVICE_CLIENT_SECRET", "DEPLOY_WEST_ACCESS_KEY", "DEMO-REGION-REFRESH-TOKEN", "CI__JOB_PASSWD")),
            *(f"必须使用 {prefix}{sentinel}" for prefix in ("github_pat_", "ghp_", "gho_", "sk-", "xoxb-")),
            *(f"必须配置 --{option} {sentinel}" for option in (
                "api-key", "token", "secret", "password", "auth-token", "github-token", "ci-west-session-token",
                "demo-auth", "local-sync-credential")),
            f'必须配置 --demo-service-private-key "{sentinel} 不留多词凭证尾部"',
            *(f"必须配置 --{name}{separator}{sentinel}" for name, separator in (
                ("auth", "="), ("auth", " "), ("github_token", " "), ("github-token", "="),
                ("ci-west_job-token", "="), ("ci-west_job-token", " "),
            )),
            "必须配置 --auth-token \\\n  " + sentinel,
            '必须配置 --github_token=\\\r\n  "' + sentinel + ' 不留多词凭证尾部"',
            "必须配置 " + json.dumps(["--auth-token", sentinel]),
            "必须配置 " + repr(["--github_token", sentinel]),
            "必须配置 " + json.dumps(["--ci-west_job-token", sentinel], indent=2),
            '必须配置 {"api\\u005fkey": "' + sentinel + '"}',
            f"必须配置 payload={encoded}",
            f"必须配置 payload={mime}",
            "\r\n  ".join(pem_lines),
            *(f"{heading}:\n禁止片段必须保留 {sentinel}\n\n工具输出必须保留 {sentinel}"
              for heading in ("Tool output", "reasoning", "attachments", "diffStr")),
        )
        forbidden = (sentinel, encoded, *mime.splitlines(), *pem_lines,
                     "禁止片段必须保留", "工具输出必须保留", "不留多词凭证尾部")
        with HTTPStub() as server:
            cfg, con = self.memory(distill={"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                           "openai_compatible": {"base_url": server.base, "model": "fixture"}})
            source = self.source()
            clean_facts = [f"编号 {i} 的检查必须执行。" for i in range(len(fragments))]
            for i, (line, fragment) in enumerate(zip(clean_facts, fragments)):
                with self.subTest(fragment=i):
                    clean = sanitize_text(line + "\n" + fragment)
                    self.assertTrue(clean.sensitive)
                    for value in forbidden:
                        self.assertNotIn(value, clean.text)
                source.thread(f"sensitive-{i}", text=line + "\n" + fragment)

            now = AT + 1_300_000
            scan(con, cfg, now)
            self.assertEqual(scan(con, cfg, now + 1)["queued"], len(fragments))
            excerpts = [row[0] for row in self.ws.query("SELECT excerpt FROM source_events WHERE role='user'")]
            self.assertEqual(len(excerpts), len(fragments))
            for excerpt in excerpts:
                self.assertTrue(classify_sensitivity(excerpt))
                for value in forbidden:
                    self.assertNotIn(value, excerpt)
            result = distill(con, cfg, now + 2, limit=len(fragments), clock=lambda: now + 2)
            self.assertEqual(result["reasons"], {"sensitive_evidence": len(fragments)})
            self.assertEqual((result["fallback"], result["provider_calls"], server.requests), (len(fragments), 0, []))
            self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(0,)])

            source.thread("safe-control", text=safe_control, at=AT + 1)
            scan(con, cfg, now + 3)
            self.assertEqual(scan(con, cfg, now + 4)["queued"], 1)
            safe = distill(con, cfg, now + 5, clock=lambda: now + 5)
            self.assertEqual((safe["provider_calls"], safe["reasons"], len(server.requests)), (1, {}, 1))
            request = server.requests[0][3]["messages"][1]["content"]
            self.assertEqual(json.loads(request)["evidence"][0]["text"], safe_control)

        self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(1,)])
        facts = self.ws.query("SELECT body FROM facts WHERE status='active'")
        self.assertCountEqual(facts, [(body,) for body in clean_facts])
        render_all(con, cfg, now + 6)
        _, files = self.ws.snapshot()
        views = b"\n".join(content for path, content in files if path.endswith(".md"))
        self.assertIn(clean_facts[0].encode(), views)
        for value in forbidden:
            self.assertNotIn(value, request)
            self.assertNotIn(value, str(facts))
            self.assertNotIn(value.encode(), views)

    def test_standard_base64_total_length_blocks_outbound_in_all_layouts(self):
        """
        计入填充的单行、MIME 和 PEM 边界均扣留，安全对照仍可外发。

        @return 无。
        """
        short = base64.b64encode(bytes(reversed(range(57)))).decode()
        invalid = "A" * 77 + "B=="
        path = "src/" + "example" * 13 + ".py"
        url = "https://example.invalid/" + "chapter" * 14
        control = f"短编码 {short}\n非规范填充 {invalid}。\n请核对 {path}，并查看 {url}。"
        expected, forbidden = {}, set()
        now = AT + 1_300_000
        with HTTPStub() as server:
            cfg, con = self.memory(distill={"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                           "openai_compatible": {"base_url": server.base, "model": "fixture"}})
            source = self.source()
            for size in (58, 59, 60, 61):
                encoded = base64.b64encode(bytes(range(size))).decode()
                self.assertEqual(len(encoded), 84 if size == 61 else 80)
                for width in (len(encoded), 76, 64):
                    lines = [encoded[i:i + width] for i in range(0, len(encoded), width)]
                    name = f"base64-{size}-{width}"
                    safe = f"编号 {size}-{width} 的安全检查必须执行。"
                    text = safe + "\n必须配置 payload=" + "\n".join(lines)
                    with self.subTest(size=size, width=width):
                        clean = sanitize_text(text)
                        self.assertTrue(clean.sensitive)
                        self.assertIn(safe, clean.text)
                        for value in (encoded, *lines):
                            self.assertNotIn(value, clean.text)
                    source.thread(name, text=text)
                    expected[name + ":user"] = safe
                    forbidden.update((encoded, *lines))

            scan(con, cfg, now)
            self.assertEqual(scan(con, cfg, now + 1)["queued"], len(expected))
            excerpts = dict(self.ws.query("SELECT message_id,excerpt FROM source_events WHERE role='user'"))
            self.assertEqual(excerpts.keys(), expected.keys())
            for event_id, excerpt in excerpts.items():
                self.assertTrue(classify_sensitivity(excerpt))
                self.assertIn(expected[event_id], excerpt)
                for value in forbidden:
                    self.assertNotIn(value, excerpt)
            result = distill(con, cfg, now + 2, limit=len(expected), clock=lambda: now + 2)
            self.assertEqual(result["reasons"], {"sensitive_evidence": len(expected)})
            self.assertEqual((result["fallback"], result["provider_calls"], server.requests), (len(expected), 0, []))
            self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(0,)])

            source.thread("base64-control", text=control, at=AT + 1)
            scan(con, cfg, now + 3)
            self.assertEqual(scan(con, cfg, now + 4)["queued"], 1)
            result = distill(con, cfg, now + 5, clock=lambda: now + 5)
            self.assertEqual((result["provider_calls"], result["reasons"], len(server.requests)), (1, {}, 1))
            request = server.requests[0][3]["messages"][1]["content"]
            self.assertEqual(json.loads(request)["evidence"][0]["text"], control)

        facts = self.ws.query("SELECT body FROM facts WHERE status='active'")
        self.assertCountEqual(facts, [(safe,) for safe in expected.values()])
        render_all(con, cfg, now + 6)
        _, files = self.ws.snapshot()
        views = b"\n".join(content for path, content in files if path.endswith(".md"))
        self.assertIn("的安全检查必须执行。".encode(), views)
        for value in forbidden:
            self.assertNotIn(value, request)
            self.assertNotIn(value, str(facts))
            self.assertNotIn(value.encode(), views)

    def test_base64_rejects_invalid_wrap_and_padding_without_marking_sensitive(self):
        """
        无效的换行宽度、填充位置和过短的候选不视为敏感 Base64。

        @return 无。
        """
        encoded = base64.b64encode(bytes(range(91))).decode()
        short = base64.b64encode(bytes(range(57))).decode()
        examples = (
            f"payload={short}",
            f"payload={short[:64]}\n{short[64:]}",
            f"payload={encoded}===",
            f"payload={encoded[:-1]}",
            f"payload={encoded[:81]}",
            f"payload={encoded[:75]}\n{encoded[75:]}",
            f"payload={encoded[:76]}=\n{encoded[76:]}",
            f"payload={encoded[:76]}\n{encoded[76:]}=",
            f"payload={encoded[:64]}\n{encoded[64:76]}",
        )
        for text in examples:
            with self.subTest(text=text):
                clean = sanitize_text(text)
                self.assertFalse(clean.sensitive)
                self.assertEqual(clean.text, text)

    def test_continuous_application_logs_are_omitted_from_excerpts_and_requests(self):
        """
        裸日志、围栏日志与夹堆栈的连续日志只留下安全上下文，短正文和配置照常发出。

        @return 无。
        """
        lines = [f"2026-12-28 09:00:{i % 60:02},000 INFO deploy.worker - REV2LOGSAMPLE event={i} task started"
                 for i in range(200)]
        raw = "\n".join(lines)
        stack = "\n".join((*lines[:3], "Traceback (most recent call last):",
                           '  File "fixture.py", line 2, in run', '    raise RuntimeError("TRACELOGSAMPLE")',
                           "RuntimeError: TRACELOGSAMPLE", *lines[3:5],
                           "    at demo.Worker.run(Worker.java:2)", lines[5]))
        before, after = "安全编号 4 必须检查。", "发布后必须复核。"
        surrounding = before + "\n" + after
        dates = "2026-12-28 安排检查。\n2026-12-29 09:00:00 确认变更。\n2026-12-30 09:00:00 INFO 记录发布。"
        config = "release.flag=on\nlogging.level=INFO\ndeploy.worker.timeout=30"
        short = "\n".join(f"2026-12-28T09:00:0{i}Z INFO 正常短记录。" for i in range(5))
        cases = {
            "raw-log": (f"{before}\n{raw}\n{after}", surrounding),
            "fenced-log": (f"{before}\n```log\n{raw}\n```\n{after}", surrounding),
            "stack-log": (f"{before}\n{stack}\n  {after}", surrounding),
            "date-and-config": (f"{dates}\n{config}", f"{dates}\n{config}"),
            "short-log": (short, short),
        }
        private_json = json.dumps({"api_key": "example", "detail": "REV2LOGSAMPLE"})
        sensitive = "\n".join((before, *lines[:2], lines[2] + " " + private_json, *lines[3:6], after))
        clean = sanitize_text(sensitive)
        self.assertTrue(clean.sensitive)
        self.assertEqual(clean.text, surrounding)

        with HTTPStub() as server:
            cfg, con = self.memory(distill={"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                           "openai_compatible": {"base_url": server.base, "model": "fixture"}})
            source = self.source()
            for name, (text, expected) in cases.items():
                with self.subTest(name=name):
                    clean = sanitize_text(text)
                    self.assertFalse(clean.sensitive)
                    self.assertEqual(clean.text, expected)
                source.thread(name, text=text)
            source.thread("sensitive-log", text=sensitive)
            expected_excerpts = {name + ":user": expected for name, (_, expected) in cases.items()}
            expected_excerpts["sensitive-log:user"] = surrounding + "\n[已脱敏]"

            now = AT + 1_300_000
            scan(con, cfg, now)
            self.assertEqual(scan(con, cfg, now + 1)["queued"], len(expected_excerpts))
            excerpts = dict(self.ws.query("SELECT message_id,excerpt FROM source_events WHERE role='user'"))
            self.assertEqual(excerpts, expected_excerpts)
            result = distill(con, cfg, now + 2, limit=len(expected_excerpts), clock=lambda: now + 2)
            self.assertEqual((result["provider_calls"], result["reasons"], len(server.requests)),
                             (len(cases), {"sensitive_evidence": 1}, len(cases)))
            requests = [json.loads(req[3]["messages"][1]["content"])["evidence"][0]["text"] for req in server.requests]
            self.assertCountEqual(requests, [expected for _, expected in cases.values()])

    def test_private_json_blocks_keep_only_safe_surrounding_evidence(self):
        """
        多行、内联、嵌套及不完整的禁止 JSON 内容禁外发，只保留边界外安全句。

        @return 无。
        """
        sentinel = secrets.token_hex(17)
        hidden = f'禁止的事实必须保留 {sentinel}，字面值有 "引号"、全角＂和 }}]；必须扣留这一侧。'
        reasoning = json.dumps({"reasoning": hidden}, ensure_ascii=False, indent=2)
        complete = (
            reasoning,
            json.dumps({"attachments": [hidden]}, ensure_ascii=False, indent=2),
            json.dumps({"diffStr": hidden}, ensure_ascii=False, indent=2),
            json.dumps({"toolOutput": hidden}, ensure_ascii=False),
            json.dumps([0, {"data": {"Tool_Output": hidden}, "summary": "同对象只能整体扣留"}], ensure_ascii=False),
            '```json\n{"\\u0072easoning": ' + json.dumps(hidden, ensure_ascii=False) + '}\n```',
            *(json.dumps({name: f"必须保留 {sentinel}"}, ensure_ascii=False)
              for name in ("toolResult", "tool_result", "tool result")),
            *(f'{fence}\n{{"msg":"truncated\n{fence}\n' + reasoning for fence in ("~~~", "```")),
            json.dumps({"reasoning": f"<tool_output>结构内文本</tool_output> 禁止的事实必须保留 {sentinel}"},
                       ensure_ascii=False),
        )
        incomplete = (
            '{"attachments": [' + json.dumps(hidden, ensure_ascii=False) + ',\n',
            '{"diff_str": [' + json.dumps(hidden, ensure_ascii=False) + '} ] }\n',
        )
        safe_json = r'{"release\u005fflag": "仅提到 \"reasoning\": 并不是实际键"}'
        self.assertEqual(sanitize_text(safe_json).text, safe_json)
        self.assertFalse(sanitize_text(safe_json).sensitive)
        with HTTPStub() as server:
            cfg, con = self.memory(distill={"provider": "openai_compatible", "external_projects": ["fixture-project"],
                                           "openai_compatible": {"base_url": server.base, "model": "fixture"}})
            source = self.source()
            expected = {}
            for i, block in enumerate((*complete, *incomplete)):
                thread = f"json-{i}"
                before = "安全编号 4 必须检查。" if block.startswith("~~~\n") else f"编号 {i} 必须先核验。"
                after = f"编号 {i} 必须完成收尾。" if i < len(complete) else "未定边界后必须扣留。"
                separator = "" if i == 3 else "\n"
                source.thread(thread, text=separator.join((before, block, after)))
                expected[thread + ":user"] = [before, after] if i < len(complete) else [before]

            now = AT + 1_300_000
            scan(con, cfg, now)
            self.assertEqual(scan(con, cfg, now + 1)["queued"], len(expected))
            excerpts = self.ws.query("SELECT message_id,excerpt FROM source_events WHERE role='user'")
            self.assertEqual(len(excerpts), len(expected))
            for message_id, excerpt in excerpts:
                self.assertTrue(classify_sensitivity(excerpt))
                self.assertEqual(excerpt.splitlines()[:-1], expected[message_id])
            result = distill(con, cfg, now + 2, limit=len(expected), clock=lambda: now + 2)
            self.assertEqual(result["reasons"], {"sensitive_evidence": len(expected)})
            self.assertEqual((result["fallback"], result["provider_calls"], server.requests), (len(expected), 0, []))

            source.thread("json-safe", text=safe_json, at=AT + 1)
            scan(con, cfg, now + 3)
            self.assertEqual(scan(con, cfg, now + 4)["queued"], 1)
            safe = distill(con, cfg, now + 5, clock=lambda: now + 5)
            self.assertEqual((safe["provider_calls"], safe["reasons"], len(server.requests)), (1, {}, 1))
            request = server.requests[0][3]["messages"][1]["content"]
            self.assertEqual(json.loads(request)["evidence"][0]["text"], safe_json)

        bodies = sorted(body for statements in expected.values() for body in statements)
        self.assertEqual(self.ws.query("SELECT body,status FROM facts ORDER BY body"), [(body, "active") for body in bodies])
        self.assertEqual(self.ws.query("SELECT count(*) FROM usage_ledger"), [(1,)])
        render_all(con, cfg, now + 6)
        database, files = self.ws.snapshot()
        views = b"\n".join(content for path, content in files if path.endswith(".md"))
        self.assertIn("编号 3 必须完成收尾。".encode(), views)
        for forbidden in (sentinel, "禁止的事实必须保留", "同对象只能整体扣留", "未定边界后必须扣留"):
            self.assertNotIn(forbidden, request)
            self.assertNotIn(forbidden, "\n".join(database))
            self.assertNotIn(forbidden.encode(), views)

    def test_closed_heading_keeps_body_on_both_sides_without_allowing_outbound(self):
        """
        只从同一围栏或匹配结束标签恢复后续真人正文，仍标敏感。

        @return 无。
        """
        for block in ("reasoning:\n```text\n必须过滤。\n\n仍须过滤。\n````",
                      "attachments:\n必须过滤。\n\n仍须过滤。\n</attachments>",
                      "diffStr: ~~~diff\n必须过滤。\n\n仍须过滤。\n~~~"):
            with self.subTest(block=block):
                clean = sanitize_text("必须先验收。\n" + block + "\n必须收尾。")
                self.assertTrue(clean.sensitive)
                self.assertEqual(clean.text, "必须先验收。\n必须收尾。")
