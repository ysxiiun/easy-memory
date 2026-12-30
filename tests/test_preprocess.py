"""
验证秘密和模型内部结构不能进入证据、蒸馏或查询输出。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import base64
import json
import secrets

from easy_memory.distill import distill
from easy_memory.preprocess import (
    ABS_REFERENCE, _iter_url_spans, build_packet, classify_sensitivity, extract_compact_paths, extract_paths, sanitize_text,
)
from easy_memory.render import render_all
from easy_memory.scan import scan
from easy_memory.validation import local_path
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

    def test_b2_01_cjk_adjacent_absolute_paths_keep_sentence_boundaries(self):
        """
        从存量正文提取独立路径，同时保留句读、正常网址及斜杠并列语句。

        @return 无。
        """
        cases = (
            ("日志置于", "/opt/acme-b2/private-dir", "[本地路径]"),
            ("目录 ", "/opt/acme-b2/other", "[本地路径]"),
            ("查看", "/etc/hosts", "[本地路径]"),
            ("查看", "/tmp/a", "[本地路径]"),
            ("查看", "/tmp", "[本地路径]"),
            ("查看", "/team-zone/infra", "[本地路径]"),
            ("目录", r"C:\staging\app.cfg", "[本地路径]"),
            ("查看", r"..\staging\app.cfg", "[本地路径]"),
            ("配置", "~/copy/tool", "~/copy/tool"),
        )
        for prefix, path, replacement in cases:
            for punctuation in "。，；）】":
                with self.subTest(path=path, punctuation=punctuation):
                    body = prefix + path + punctuation
                    expected = {path.replace("\\", "/")}
                    self.assertEqual(extract_paths(body), expected)
                    self.assertEqual(extract_compact_paths(body), expected)
                    self.assertEqual(sanitize_text(body).text, prefix + replacement + punctuation)

        prose = ("实付/实收、研发/测试/上线、高/中/低、src/core.py、gpt-6.3-astra/high、"
                 "查看https://example.invalid/指南/opt/current。")
        self.assertEqual(sanitize_text(prose).text, prose)
        self.assertEqual(extract_paths(prose), {"src/core.py", "gpt-6.3-astra/high"})
        self.assertEqual(extract_compact_paths(prose), {"src/core.py", "gpt-6.3-astra/high"})
        root = self.ws.project
        self.assertEqual(sanitize_text(f"部署目录{root}。", project=root).text, "部署目录项目目录。")
        self.assertEqual(sanitize_text(f"查看{root}/src/core.py。", project=root).text, "查看./src/core.py。")

    def test_b3_01_absolute_references_accept_colons_and_punctuation(self):
        """
        半角分隔不挡住本地路径，盘符和句读不得被误当成路径的一部分。

        @return 无。
        """
        path = "/opt/acme-b3/private-dir"
        cases = [(prefix, path, "[本地路径]")
                 for prefix in ("日志置于:", "日志置于：", "日志置于: ", "path=", "path:", ",", ";", "(", "[", "{")]
        cases += [("部署目录:", root + "/excluded-tree-701/infra", "[本地路径]")
                  for root in ("/tmp/fixture", "/private/tmp/fixture")]
        cases += [("查看:", ref, "[本地路径]") for ref in (r"C:\secret\dir", "C:/secret/dir", "../secret/dir")]
        cases.append(("查看:", "~/secret/dir", "~/secret/dir"))

        for prefix, reference, replacement in cases:
            with self.subTest(prefix=prefix, reference=reference):
                text = prefix + reference + "。"
                self.assertEqual(ABS_REFERENCE.findall(text), [reference])
                expected = {reference.replace("\\", "/")}
                self.assertEqual(extract_paths(text), expected)
                self.assertEqual(extract_compact_paths(text), expected)
                self.assertEqual(sanitize_text(text).text, prefix + replacement + "。")

        host = "example.com"
        prose = "、".join(("src/core.py", f"https://{host}/a/b", f"https://{host}:8443/a/b", f"{host}/foo",
                         f"{host}:8443/a/b", "实付/实收", "研发/测试/上线", "gpt-6.3-astra/high")) + "。"
        self.assertEqual(ABS_REFERENCE.findall(prose), [])
        self.assertEqual(sanitize_text(prose).text, prose)
        self.assertEqual(extract_paths(prose), {"src/core.py", "gpt-6.3-astra/high"})
        self.assertEqual(extract_compact_paths(prose), {"src/core.py", "gpt-6.3-astra/high"})

    def test_b2_02_and_03_file_references_share_line_suffix_and_boundary(self):
        """
        行号从同一字面语法剥除，反引号中的完整文件名单独核对。

        @return 无。
        """
        cases = (
            ("复核 `forged.xyz#L5`。", {"forged.xyz"}),
            ("复核 `forged.tar.gz#L10-L18`。", {"forged.tar.gz"}),
            ("复核 `fake file.xyz`。", {"fake file.xyz"}),
            ("复核 `fake file.toml`。", {"fake file.toml"}),
            ("复核 ` 中文 文件.toml:8-12 `。", {"中文 文件.toml"}),
            ("复核 `src/core.py#L12`。", {"src/core.py"}),
            ("复核 `config.toml:12`。", {"config.toml"}),
            ("复核config.toml:12。", {"config.toml"}),
            ("复核 config.toml:12。", {"config.toml"}),
            ("复核forged.xyz#L5。", {"forged.xyz"}),
            ("复核forged.tar.gz#L10-L18。", {"forged.tar.gz"}),
            ("`v0.3.0`、`0.3.0`、`fn(stableSymbol).vue`、`https://example.invalid/doc.vue#L2`。", set()),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(extract_compact_paths(body), expected)

    def test_b3_02_file_coordinates_and_unmatched_backtick_content_are_checked(self):
        """
        完整的行列标记不进入文件名，未命中的反引号块仍按裸文件规则提取。

        @return 无。
        """
        suffixes = (":5", ":12-18", ":12:3", ":5:7", ":12:3-14:5", "#L5", "#L10-L18", "#L10-18", "#L10C3", "#L10C3-L18C5")
        for suffix in suffixes:
            with self.subTest(suffix=suffix):
                self.assertEqual(extract_compact_paths(f"复核:forged.xyz{suffix}。"), {"forged.xyz"})
                self.assertEqual(extract_compact_paths(f"复核`forged.xyz{suffix}`。"), {"forged.xyz"})
                self.assertEqual(extract_paths(f"复核 src/core.py{suffix}。"), {"src/core.py"})

        cases = (
            ("复核:config.toml:12:3。", {"config.toml"}),
            ("复核` 中文 文件.toml:12:3 `。", {"中文 文件.toml"}),
            ("复核`检查 (forged.xyz:5:7) 后确认`。", {"forged.xyz"}),
            ("复核`检查 (forged.py) 后确认`。", {"forged.py"}),
            ("复核:example.invalid:8443、`https://example.invalid/forged.xyz:5:7`。", set()),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_compact_paths(text), expected)

    def test_r2_b0_01_url_boundary_does_not_hide_adjacent_local_references(self):
        """
        ASCII 网址在外部括号和中文处结束，保留合法网址中的成对括号、查询和片段。

        @return 无。
        """
        host, wiki = "example.com", "en.wikipedia.org"
        url = f"https://{host}/a/b"
        path = "/opt/acme-r2/private-dir"
        prefixes = (f"参考({url})", f"参考[{url}]", f"参考{{{url}}}", f"参考{url}", f'"参考({url})')
        for prefix in prefixes:
            suffix = '。"' if prefix.startswith('"') else "。"
            text = f"{prefix}日志置于:{path}{suffix}"
            with self.subTest(prefix=prefix):
                self.assertEqual([text[left:right] for left, right in _iter_url_spans(text)], [url])
                self.assertEqual(sanitize_text(text).text, f"{prefix}日志置于:[本地路径]{suffix}")
                self.assertEqual(extract_paths(text), {path})
                self.assertEqual(extract_compact_paths(text), {path})

        for safe in (f"https://{host}:8443/a/b", f"https://{wiki}/wiki/Python_(language)", f"{url}?x=1&y=2#sec",
                     f"{url}?tag[]=ok", f"{url}/%E6%8C%87%E5%8D%97"):
            with self.subTest(url=safe):
                text = f"参考({safe}?!),。"
                self.assertEqual([text[left:right] for left, right in _iter_url_spans(text)], [safe])
                self.assertEqual(sanitize_text(text).text, text)
                self.assertEqual(extract_paths(text), set())
                self.assertEqual(extract_compact_paths(text), set())

        iri = f"https://{host}/指南/opt/current"
        text = f"{iri}。日志置于:{path}。"
        self.assertEqual([text[left:right] for left, right in _iter_url_spans(text)], [iri])
        self.assertEqual(sanitize_text(text).text, f"{iri}。日志置于:[本地路径]。")
        self.assertEqual(extract_compact_paths(text), {path})

    def test_r2_b0_02_unicode_filenames_respect_delimiters_and_source_names(self):
        """
        区分完整 Unicode 文件名与紧邻中文动词的 ASCII 文件名，网址不吞并后续引用。

        @return 无。
        """
        host = "example.com"
        suffixes = (
            ("复核:伪造.py:12。", "伪造.py"), ("复核:伪造.xyz#L5。", "伪造.xyz"),
            ("复核 伪造2026.xyz:5:7。", "伪造2026.xyz"), ("复核:伪造.py。", "伪造.py"),
            ("复核:伪造2026.py:12。", "伪造2026.py"), ("复核config.toml:12。", "config.toml"),
            ("复核 复核config.toml:12。", "复核config.toml"), ("复核:中文配置.toml:12。", "中文配置.toml"),
            ("中文配置.toml。", "中文配置.toml"), ("复核:résumé_v2.PY:12:3。", "résumé_v2.PY"),
        )
        for text, filename in suffixes:
            with self.subTest(text=text):
                self.assertEqual(extract_compact_paths(text), {filename})

        for ref, filename in (("forged.xyz#L5", "forged.xyz"), ("forged.py:12", "forged.py"),
                              ("config.toml:12", "config.toml"), ("中文配置.toml:12", "中文配置.toml")):
            with self.subTest(ref=ref):
                self.assertEqual(extract_compact_paths(f"参考(https://{host}/a/b)复核:{ref}。"), {filename})

    def test_r2_b1_01_double_slashes_separate_local_roots_from_web_urls(self):
        """
        双斜杠可引出本机根，平衡括号属于路径；明确的网络主机仍是网址。

        @return 无。
        """
        cases = (("日志目录=", "//opt/acme-r2/secondary"), ("部署目录=", "//tmp/fixture/./excluded-tree-(701)"))
        for prefix, path in cases:
            with self.subTest(path=path):
                text = prefix + path + "。"
                self.assertEqual(sanitize_text(text).text, prefix + "[本地路径]。")
                self.assertEqual(extract_paths(text), {path})
                self.assertEqual(extract_compact_paths(text), {path})
                self.assertTrue(local_path(path))

        host = "example.com"
        url = f"//{host}/a/(b)/d"
        text = f"参考 [{url}]。"
        self.assertEqual([text[left:right] for left, right in _iter_url_spans(text)], [url])
        self.assertEqual(sanitize_text(text).text, text)
        self.assertEqual(extract_compact_paths(text), set())
        self.assertEqual(extract_paths(f"[网页]({url})。"), set())

    def test_r2_b1_02_unicode_locations_follow_general_delimiters(self):
        """
        通用标点和全角坐标可引出完整文件名，无显式分隔的 ASCII 引用不被合并。

        @return 无。
        """
        host = "example.com"
        url = f"https://{host}/a/b"
        cases = (
            (f"参考({url})伪造.py:12。", "伪造.py"), (f"参考({url})伪造.xyz#L5。", "伪造.xyz"),
            ("复核《伪造.py:12》。", "伪造.py"), ("复核《伪造.xyz#L5》。", "伪造.xyz"),
            ("复核:伪造.xyz：12。", "伪造.xyz"), ("复核〈伪造.xyz：12：3〉。", "伪造.xyz"),
            ("复核—伪造.xyz:12。", "伪造.xyz"), ("复核:伪造config.toml:12。", "伪造config.toml"),
            ("复核 伪造config.toml:12。", "伪造config.toml"), ("复核config.toml:12。", "config.toml"),
        )
        for text, filename in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_compact_paths(text), {filename})

    def test_r2_b1_04_url_spans_preserve_nested_pairs_and_stop_at_outer_delimiters(self):
        """
        保留网址内部多层配对括号和明确分隔的国际化段，不吞末尾括号及本地引用。

        @return 无。
        """
        host = "example.com"
        base = f"https://{host}"
        for url in (f"{base}/a/(b(c))/d", f"{base}/a/[(b[c])]/d", f"{base}/a/(b)/d",
                    f"{base}:8443/a/b", f"{base}/指南?查询#片段/x"):
            with self.subTest(url=url):
                text = f"参考({url}!)。"
                self.assertEqual([text[left:right] for left, right in _iter_url_spans(text)], [url])
                self.assertEqual(sanitize_text(text).text, text)
                self.assertEqual(extract_paths(text), set())
                self.assertEqual(extract_compact_paths(text), set())

        path = "/opt/acme-r2/private-dir"
        url = base + "/a/(b(c))/d"
        for tail in (")", "]", "(悬挂"):
            text = f"参考{url}{tail}日志置于:{path}。"
            self.assertEqual([text[left:right] for left, right in _iter_url_spans(text)], [url])
            self.assertEqual(sanitize_text(text).text, f"参考{url}{tail}日志置于:[本地路径]。")
            self.assertEqual(extract_compact_paths(text), {path})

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

    def test_packet_keeps_local_excerpt_and_caps_the_same_outgoing_evidence(self):
        """
        两种证据投影复用持久化身份，只有本地得到完整清洁正文。

        @return 无。
        """
        excerpt = "核" * 401 + "x"
        rows = [{"seq": 4, "role": "user", "excerpt": excerpt, "id": 71}]
        local, = build_packet("p_fixture", rows, 4, excerpt_bytes=None).evidence
        outgoing, = build_packet("p_fixture", rows, 4).evidence
        self.assertEqual((local.id, local.event_id, local.text), ("e4", 71, excerpt))
        self.assertEqual((outgoing.id, outgoing.event_id, outgoing.text), ("e4", 71, "核" * 341))
        self.assertEqual(len(outgoing.text.encode()), 1023)

    def test_no_secret_persistence_or_outbound_for_sensitive_session(self):
        """
        敏感会话只保留安全语句、禁用外发，且输出和落库均无原始秘密。

        @return 无。
        """
        sentinel = secrets.token_hex(17)
        cfg, con = self.memory(distill={"provider": "qoder_cli",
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
            cfg, con = self.memory(distill={"provider": "openai_compatible",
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
            cfg, con = self.memory(distill={"provider": "openai_compatible",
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
            cfg, con = self.memory(distill={"provider": "openai_compatible",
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
            cfg, con = self.memory(distill={"provider": "openai_compatible",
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
