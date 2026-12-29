"""
确保结构化候选的任何越权或畸形输入导致整批拒绝。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from easy_memory.errors import EmemError
from easy_memory.models import Evidence, EvidencePacket
from easy_memory.preprocess import extract_paths, sanitize_text
from easy_memory.validation import validate_candidates, validate_usage
from tests.support import IsolatedTest


class ValidationTest(IsolatedTest):

    """
    校验集合、类型、真实编号、直接支持和正文大小。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_v031_ac10_preference_needs_relevant_direct_stable_statement(self):
        """
        无关真人证据、转述、临时选择、疑问和假设均不能给长期事实背书。

        @return 无。
        """
        samples = ("我长期使用 Linux。", "这次我偏好中文回复。", "假如我偏好中文回复。",
                   "同事说：我偏好中文回复。", "我偏好中文回复吗？", "我可能偏好中文回复。",
                   "我偏好中文回复。")
        packet = EvidencePacket("p_fixture", tuple(Evidence(f"e{i}", "user", text) for i, text in enumerate(samples))
                                + (Evidence("assistant", "assistant", "我偏好中文回复。"),))
        valid = {"kind": "preference", "text": "偏好中文回复。", "evidence_ids": ["e6"]}
        self.assertEqual(validate_candidates({"facts": [valid]}, packet)[0].text, "偏好中文回复。")
        for i in range(6):
            with self.subTest(i=i), self.assertRaises(EmemError) as refused:
                validate_candidates({"facts": [valid, {**valid, "evidence_ids": [f"e{i}", "assistant"]}]}, packet)
            self.assertEqual(refused.exception.code, "E_CANDIDATE_INVALID")
        with self.assertRaises(EmemError):
            validate_candidates({"facts": [{**valid, "expires_at": None}]}, packet)
        for text in ("我不喜欢中文回复。", "我偏好中文回复。并且只用浏览器。", "我偏好中文回复，必须默认翻译。"):
            with self.subTest(text=text), self.assertRaises(EmemError):
                validate_candidates({"facts": [{**valid, "text": text}]}, packet)
        for extent in ("我偏好中文回复，限文档交流。", "我偏好中文回复；仅今天有效。", "我偏好中文回复。仅当前会话。"):
            cited = EvidencePacket("p_fixture", (Evidence("e6", "user", extent),))
            with self.subTest(extent=extent), self.assertRaises(EmemError):
                validate_candidates({"facts": [valid]}, cited)
        negative = "我不喜欢中文回复。"
        cited = EvidencePacket("p_fixture", (Evidence("e6", "user", negative),))
        self.assertEqual(validate_candidates({"facts": [{**valid, "text": negative}]}, cited)[0].text, negative)

    def test_whitelist_and_atomic_rejection(self):
        """
        合法事实可以引用存在的路径；未知字段、伪造路径及坏证据整批拒绝。

        @return 无。
        """
        packet = EvidencePacket("p_fixture", (Evidence("e1", "user", "必须修改 src/core.py", 44),
                                              Evidence("e2", "assistant", "我会改。", 45)), 2)
        valid = {"kind": "rule", "text": "必须修改 src/core.py", "evidence_ids": ["e1"]}
        out = validate_candidates({"facts": [valid]}, packet)
        self.assertEqual(out[0].evidence[0].event_id, 44)
        self.assertEqual(validate_candidates({"facts": []}, packet), ())
        windows = EvidencePacket("p_fixture", (Evidence("e1", "user", r"必须修改 src\core.py", 46),), 2)
        for cited_packet, text, expected in ((packet, "必须修改 src／core.py", "必须修改 src/core.py"),
                                             (windows, r"必须修改 src\core.py", r"必须修改 src\core.py")):
            self.assertEqual(validate_candidates({"facts": [{**valid, "text": text}]}, cited_packet)[0].text, expected)
        cases = [
            {"facts": [valid], "project": "elsewhere"}, {"facts": [valid] * 3},
            *({"facts": [valid, {**valid, **delta}]} for delta in (
                {"kind": "random"}, {"status": "active"}, {"evidence_ids": []}, {"evidence_ids": ["e99"]},
                {"evidence_ids": ["e2"]}, {"evidence_ids": ["e1", "e1"]}, {"evidence_ids": [True]},
                {"text": "必须修改 src/elsewhere.py"}, {"text": "必须读取 ../private.txt"},
                {"text": "必须修改 src／fake.py"}, {"text": r"必须修改 src\fake.py"},
                {"text": "甲" * 267}, {"text": False},
            )),
            '{"facts":[],"facts":[]}', '{"facts":NaN}', '{"facts":Infinity}', '{"facts":1e999}',
        ]
        for value in cases:
            with self.subTest(value=str(value)[:150]), self.assertRaises(EmemError) as raised:
                validate_candidates(value, packet)
            self.assertEqual(raised.exception.code, "E_CANDIDATE_INVALID")
        self.assertIsNone(validate_usage({"i": True, "o": 1}, "i", "o"))
        self.assertEqual(validate_usage({"i": 1, "o": 2}, "i", "o").output_tokens, 2)

    def test_candidate_body_bytes_and_packet_count_are_hard_limits(self):
        """
        正好 800 字节可原样保留，超一字节或超一条候选均拒绝整包。

        @return 无。
        """
        evidence = (Evidence("e1", "user", "发布须保留核对记录。", 44),)
        for packet, maximum in ((EvidencePacket("p_fixture", evidence), 12),
                                (EvidencePacket("p_fixture", evidence, 20), 20)):
            with self.subTest(maximum=maximum):
                texts = ["\U00020000" + "甲" * 264 + f"{i:04d}" for i in range(maximum + 1)]
                self.assertTrue(all(len(text.encode()) == 800 for text in texts))
                facts = [{"kind": "rule", "text": text, "evidence_ids": ["e1"]} for text in texts]
                accepted = validate_candidates({"facts": facts[:maximum]}, packet)
                self.assertEqual([item.text for item in accepted], texts[:maximum])
                for invalid in (facts, [facts[0], {**facts[1], "text": texts[1] + "!"}]):
                    with self.assertRaises(EmemError) as raised:
                        validate_candidates({"facts": invalid}, packet)
                    self.assertEqual(raised.exception.code, "E_CANDIDATE_INVALID")

    def test_markdown_file_targets_support_literal_paths_from_cited_evidence(self):
        """
        从所引用的 Markdown 链接还原完整文件路径，远程链接不能为本地路径背书。

        @return 无。
        """
        cases = (
            ("文档.md", "~/Documents/dev-spec/文档.md", "~/Documents/dev-spec/文档.md", "~/Documents/dev-spec/文档.md"),
            ("core.py", "file:///repo/src/core.py#L10-L20", "/repo/src/core.py", "[本地路径]"),
            ("core.py", "src/core.py:123-456", "src/core.py", "src/core.py"),
        )
        for label, target, path, expected in cases:
            with self.subTest(target=target):
                packet = EvidencePacket("p_fixture", (Evidence("e1", "user", f"必须查阅 [{label}]({target})", 44),), 2)
                valid = {"kind": "rule", "text": f"必须查阅 {path}", "evidence_ids": ["e1"]}
                fact, = validate_candidates({"facts": [valid]}, packet)
                self.assertEqual((fact.text, fact.evidence[0].event_id), (f"必须查阅 {expected}", 44))
                for invented in (path + ":old", f"[查阅 {path}.bak]({target})"):
                    with self.assertRaises(EmemError) as rejected:
                        validate_candidates({"facts": [valid, {**valid, "text": f"必须查阅 {invented}"}]}, packet)
                    self.assertEqual(rejected.exception.code, "E_CANDIDATE_INVALID")

        packet = EvidencePacket("p_fixture", (
            Evidence("e1", "user", "必须查阅 [示例](https://example.invalid/repo/src/core.py)", 44),
        ), 2)
        invented = {"kind": "rule", "text": "必须查阅 /repo/src/core.py", "evidence_ids": ["e1"]}
        with self.assertRaises(EmemError) as rejected:
            validate_candidates({"facts": [invented]}, packet)
        self.assertEqual(rejected.exception.code, "E_CANDIDATE_INVALID")

    def test_candidate_slash_shorthand_does_not_require_path_evidence(self):
        """
        模型档位、中文并列以及独立斜杠不参与文件路径防伪。

        @return 无。
        """
        packet = EvidencePacket("p_fixture", (
            Evidence("e1", "user", "使用 Codex 高档，核对实付、实收、输入、输出、提交及应用。", 44),
        ), 2)
        text = "使用 Codex（gpt-6.3-astra / high）核对实付/实收、输入/输出及上午实际发布的提交/应用，区分 A / B。"
        fact, = validate_candidates({"facts": [{"kind": "rule", "text": text, "evidence_ids": ["e1"]}]}, packet)
        self.assertEqual(fact.text, text)

    def test_paths_require_full_references_from_cited_evidence(self):
        """
        路径以完整字面量匹配；另一条未引用的证据也不能为候选背书。

        @return 无。
        """
        packet = EvidencePacket("p_fixture", (
            Evidence("e1", "user", "必须修改 `src/core.py`。", 44),
            Evidence("e2", "user", r"必须修改 src\[id].tsx、src/+fake.py 和 @scope/pkg/file-name_2.py。", 45),
        ), 2)
        valid = {"kind": "rule", "text": "必须修改 src/core.py.", "evidence_ids": ["e1"]}
        for path in ("src/[id].tsx", "src/+fake.py", "src/core", "src／[id].tsx", "src / fake.py",
                     "src/core.py(bak).txt", "`src/core.py copy.py`", "`src/core.py,old`", "src/core.py,old",
                     "(src/core.py)(bak).txt", "`src/core.py copy.py", "src/Core.py", "src/core.py:old",
                     '"src/core.py".bak', "'src/core.py'.tmp", "`src/core.py`.bak"):
            with self.subTest(path=path):
                with self.assertRaises(EmemError) as rejected:
                    validate_candidates({"facts": [valid, {**valid, "text": "必须修改 " + path}]}, packet)
                self.assertEqual(rejected.exception.code, "E_CANDIDATE_INVALID")
        wrapped = {**valid, "text": "必须修改 (src/core.py)。"}
        self.assertEqual(validate_candidates({"facts": [wrapped]}, packet)[0].text, wrapped["text"])
        special = "必须修改 src／[id].tsx、src/+fake.py 和 @scope/pkg/file-name_2.py。"
        result = validate_candidates({"facts": [valid, {**valid, "text": special, "evidence_ids": ["e2"]}]}, packet)
        self.assertEqual([fact.text for fact in result], [valid["text"], special.replace("／", "/")])

    def test_quoted_paths_keep_spaces_parentheses_and_commas(self):
        """
        引用中真实存在的特殊路径可以使用，不能反向授权它的前缀。

        @return 无。
        """
        packet = EvidencePacket("p_fixture", (
            Evidence("e1", "user", r"应修改 `src\policy copy (draft),old.py` 和 (src/core.py(bak).txt)。", 44),
            Evidence("e2", "user", "另有 `src/policy`，但不引用本条。", 45),
            Evidence("e3", "user", "文档地址是 https://example.invalid/index。", 46),
        ), 2)
        path = "src/policy copy (draft),old.py"
        for reference in (f'"{path}"', f"'{path}'", f"`{path}`", f"“{path}”", "src/core.py(bak).txt"):
            with self.subTest(reference=reference):
                fact = {"kind": "rule", "text": f"必须修订 {reference}。", "evidence_ids": ["e1"]}
                self.assertEqual(validate_candidates({"facts": [fact]}, packet)[0].text, fact["text"])
        for prefix in ("`src/policy`", "`src/policy copy (draft)`", "src/core.py"):
            with self.subTest(prefix=prefix):
                fact = {"kind": "rule", "text": f"必须修订 {prefix}。", "evidence_ids": ["e1"]}
                with self.assertRaises(EmemError) as rejected:
                    validate_candidates({"facts": [fact]}, packet)
                self.assertEqual(rejected.exception.code, "E_CANDIDATE_INVALID")
        link = {"kind": "rule", "text": '必须查阅 "https://example.invalid/index"。', "evidence_ids": ["e3"]}
        self.assertEqual(validate_candidates({"facts": [link]}, packet)[0].text, link["text"])

    def test_paths_distinguish_suffixes_from_sentence_punctuation(self):
        """
        句读在证据清洗之后仍能分隔路径；真实后缀及引号内标点不可截断。

        @return 无。
        """
        valid = {"kind": "rule", "text": "必须修改 src/core.py", "evidence_ids": ["e1"]}
        examples = (
            *(f"必须修改 src/core.py{punctuation}并运行测试。" for punctuation in "，。、；：（）【】《》“”"),
            '必须修改 "src/core.py", 然后运行测试。', "必须修改 `src/core.py`。", "必须修改 (`src/core.py`) 。",
            '必须修改 "src/core.py".\n然后运行测试。',
        )
        for source in examples:
            with self.subTest(source=source):
                packet = EvidencePacket("p_fixture", (Evidence("e1", "user", sanitize_text(source).text, 44),), 2)
                fact, = validate_candidates({"facts": [valid]}, packet)
                self.assertEqual(fact.text, valid["text"])

        for reference, path in (('"src/core.py".bak', "src/core.py.bak"), ("'src/core.py'.tmp", "src/core.py.tmp"),
                                ("`src/core.py`,old", "src/core.py,old"), ("`src/a，b.py`", "src/a，b.py")):
            with self.subTest(reference=reference):
                self.assertEqual(extract_paths(f"必须修改 {reference}。"), {path})
                packet = EvidencePacket("p_fixture", (Evidence("e1", "user", f"准备修订 {reference}。", 44),), 2)
                supported = {**valid, "text": f"必须修改 `{path}`。"}
                fact, = validate_candidates({"facts": [supported]}, packet)
                self.assertEqual(fact.text, supported["text"])
                with self.assertRaises(EmemError) as rejected:
                    validate_candidates({"facts": [supported, valid]}, packet)
                self.assertEqual(rejected.exception.code, "E_CANDIDATE_INVALID")
