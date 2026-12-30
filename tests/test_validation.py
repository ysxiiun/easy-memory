"""
核对严格候选文档、逐条过滤、证据绑定及回包清洗。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import json
from collections import Counter

from easy_memory.errors import EmemError
from easy_memory.models import CompactFact, CompactPacket, CompactProject, Evidence, EvidencePacket, Kind
from easy_memory.preprocess import extract_paths
from easy_memory.validation import validate_candidates, validate_compact_result, validate_usage
from tests.support import AT, IsolatedTest


class ValidationTest(IsolatedTest):

    """
    用独立候选夹具验证核心的接收顺序与隐私边界。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_document_wrappers_and_whole_batch_failures(self):
        """
        围栏不改变严格 JSON 完整性，只有文档和必要根结构错误才拒绝整个批次。

        @return 无。
        """
        packet = EvidencePacket("p_fixture", ())
        for raw in ('\t {"facts":[]} \n', '  ```JSON\r\n{"facts":[]}\r\n```  ', '```\n{"facts":[]}\n```'):
            with self.subTest(raw=raw):
                self.assertEqual(validate_candidates(raw, packet), ())
        for raw in ('{"facts":[],"facts":[]}', '{"facts":NaN}', '{"facts":Infinity}', '{"facts":1e999}',
                    '{"facts":[', '{"facts":[]}{}', '说明：{"facts":[]}', '```json\n```\n{"facts":[]}\n```\n```'):
            filtered = Counter()
            with self.subTest(raw=raw), self.assertRaises(EmemError) as refused:
                validate_candidates(raw, packet, filtered_reasons=filtered)
            self.assertEqual((refused.exception.code, filtered), ("E_CANDIDATE_INVALID", {"json_invalid": 1}))
        for raw in ('[1]', '{}', '{"facts":null}', '{"facts":"[]"}'):
            filtered = Counter()
            with self.subTest(raw=raw), self.assertRaises(EmemError) as refused:
                validate_candidates(raw, packet, filtered_reasons=filtered)
            self.assertEqual((refused.exception.code, filtered), ("E_CANDIDATE_INVALID", {"schema_invalid": 1}))

    def test_mixed_items_use_first_reason_and_keep_every_legal_candidate(self):
        """
        先验类型再验引用，逐条剔除敏感或太长的内容；扩展字段不参与控制。

        @return 无。
        """
        evidence = (Evidence("e1", "user", "方案要求保留检查记录。", 44),
                    Evidence("e2", "assistant", "收到。", 45))
        packet = EvidencePacket("p_fixture", evidence, 2)
        valid = {"kind": "rule", "text": "必须核对 src/other.py 与中文配置.toml:12。", "evidence_ids": ["e1"]}
        secret_text = "api_key=fixture" + "0011223344556677"
        rows = [None, {"kind": "unknown", "text": secret_text},
                {**valid, "text": False}, {**valid, "text": ""}, {**valid, "text": "\ud800"},
                {"kind": "note", "text": "缺少引用"},
                *({**valid, "evidence_ids": ids, "text": secret_text} for ids in
                  ([], "e1", ["e99"], ["e2"], ["e1", "e1"], [True])),
                {**valid, "text": secret_text}, {**valid, "status": "review"},
                {**valid, "kind": "decision", "text": "保留核对步骤。"}]
        filtered = Counter()
        result = validate_candidates(json.dumps({"facts": rows, "project": "ignored"}), packet, filtered_reasons=filtered)
        self.assertEqual([item.text for item in result], [valid["text"], "保留核对步骤。"])
        self.assertEqual(result[0].evidence, (evidence[0],))
        self.assertEqual(filtered, {"invalid_item": 5, "invalid_evidence": 7, "sensitive_output": 1})
        self.assertIsNone(validate_usage({"i": True, "o": 1}, "i", "o"))
        self.assertEqual(validate_usage({"i": 1, "o": 2}, "i", "o").output_tokens, 2)

    def test_transcribed_preference_only_binds_explicit_nonsensitive_user_proofs(self):
        """
        外部转述只使用实际引用的真人证据，本地仍要求完整稳定自述。

        @return 无。
        """
        user = Evidence("e1", "user", "平时我喜欢直接先看结论再看细节。", 44)
        packet = EvidencePacket("p_fixture", (user, Evidence("e2", "assistant", "好的。", 45),
                                Evidence("e3", "user", "补充记录。", 46), Evidence("e4", "user", "[已脱敏]", 47)))
        fact = {"kind": "preference", "text": "回复应先给结论，随后展开细节。", "evidence_ids": ["e1", "e2", "e4"]}
        rejected = [{**fact, "evidence_ids": ["e2", "e4"]}, {**fact, "evidence_ids": ["e1", "unknown"]}]
        filtered = Counter()
        got, = validate_candidates({"facts": [*rejected, fact]}, packet, filtered_reasons=filtered)
        self.assertEqual((got.text, got.evidence, filtered), (fact["text"], (user,), {"invalid_evidence": 2}))
        self.assertEqual(validate_candidates({"facts": [fact]}, packet, external=False), ())
        self.assertEqual(validate_candidates({"facts": [*rejected]}, packet), ())

    def test_candidate_limits_are_measured_after_cleaning_and_count_only_valid_items(self):
        """
        1200 字节完整保留，1201 字节拒绝；前置坏候选不挤占后续有效额度。

        @return 无。
        """
        evidence = (Evidence("e1", "user", "发布须保留核对记录。", 44),)
        for maximum in (12, 20):
            with self.subTest(maximum=maximum):
                packet = EvidencePacket("p_fixture", evidence, maximum)
                texts = ["\U00020000" + "甲" * 397 + f"{i:05d}" for i in range(maximum + 1)]
                self.assertTrue(all(len(text.encode()) == 1200 for text in texts))
                facts = [{"kind": "rule", "text": "  " + text + "\t", "evidence_ids": ["e1"]} for text in texts]
                filtered = Counter()
                items = [{**facts[0], "text": texts[0] + "!"}, *facts]
                accepted = validate_candidates({"facts": items}, packet, filtered_reasons=filtered)
                self.assertEqual([item.text for item in accepted], texts[:maximum])
                self.assertEqual(filtered, {"invalid_item": 2})

    def test_uncited_relative_paths_and_private_directory_redaction(self):
        """
        普通路径、特殊文件名和公开网址可以写入；本机绝对定位仍由清洗器处理。

        @return 无。
        """
        packet = EvidencePacket("p_fixture", (Evidence("e1", "user", "核对多个模块。", 44),))
        cases = [(ref, ref) for ref in (
            "src/[id].tsx", "src/core.py(bak).txt", "`src/core.py copy.py`", "`a，b.py`", "'src/core.py'.tmp",
            "src/Core.py", "中文配置.toml:12", "https://example.invalid/repo/src/core.py", "实付/实收 A / B",
        )] + [("src／[id].tsx", "src/[id].tsx"), ("/Users" + "/fixture/a.py", "~/a.py"),
              ("/home" + "/fixture/a.py", "~/a.py"), ("C:\\Users" + r"\fixture\a.py", r"~\a.py"),
              ("/repo/src/core.py", "[本地路径]"), ("../private.txt", "[本地路径]")]
        for reference, expected in cases:
            with self.subTest(reference=reference):
                fact = {"kind": "rule", "text": f"必须核对 {reference}。", "evidence_ids": ["e1"]}
                accepted, = validate_candidates({"facts": [fact]}, packet)
                self.assertEqual(accepted.text, f"必须核对 {expected}。")
        for reference, path in (('"src/core.py".bak', "src/core.py.bak"), ("'src/core.py'.tmp", "src/core.py.tmp"),
                                ("`src/core.py`,old", "src/core.py,old"), ("`src/a，b.py`", "src/a，b.py")):
            self.assertEqual(extract_paths(f"必须修改 {reference}。"), {path})

    def test_global_compact_rejects_wrong_shapes_and_empty_briefs(self):
        """
        有效的另一栏不能掩盖字段类型错误；两栏均无有效正文时仍整份拒收。

        @return 无。
        """
        profile = "长期偏好。"
        fact = CompactFact(1, "a1", 1, Kind.PREFERENCE, "manual", profile, "fixture", AT, AT)
        packet = CompactPacket("global", (fact,), (CompactProject("p_1", (), AT),))
        work = {"p_1": "合格主线。"}
        cases = [(profile, value, {}) for value in ("主线", 123, None, False)]
        cases += [(value, work, {}) for value in ([123], [profile, 123], {}, None)]
        cases += [([], {}, {}), ("", {"p_1": "暂无可核实记录。"}, {"invalid_workstream": 1})]
        for preferences, workstreams, item_filters in cases:
            with self.subTest(preferences=preferences, workstreams=workstreams):
                filtered = Counter()
                body = {"preferences": preferences, "workstreams": workstreams}
                with self.assertRaises(EmemError) as refused:
                    validate_compact_result({"retirements": [], "brief": body}, packet, filtered_reasons=filtered)
                self.assertEqual((refused.exception.code, refused.exception.details["reason"], filtered),
                                 ("E_CANDIDATE_INVALID", "schema_invalid", {"schema_invalid": 1, **item_filters}))

        body = {"preferences": ["# 偏好一", "- 偏好二", "甲" * 1200], "workstreams": {}}
        filtered = Counter()
        accepted = validate_compact_result({"retirements": [], "brief": body}, packet, filtered_reasons=filtered)
        self.assertEqual(json.loads(accepted.brief_json), {"preferences": "偏好一\n偏好二", "workstreams": []})
        self.assertEqual(filtered, {"truncated": 1})

    def test_global_compact_rejects_hard_secrets_in_alternate_shapes(self):
        """
        两种字典主线值及画像数组内的硬敏感内容都拒收整份简报。

        @return 无。
        """
        packet = CompactPacket("global", projects=(CompactProject("p_1", (), AT),))
        secret = "Bearer " + "fixtureonly0011223344556677"
        work = {"p_1": "合格主线。"}
        cases = (("", {"p_1": secret}), ("", {**work, "p_unknown": {"summary": secret}}), (["偏好一", secret], work))
        for i, (preferences, workstreams) in enumerate(cases):
            with self.subTest(case=i):
                filtered = Counter()
                body = {"preferences": preferences, "workstreams": workstreams}
                with self.assertRaises(EmemError) as refused:
                    validate_compact_result({"retirements": [], "brief": body}, packet, filtered_reasons=filtered)
                self.assertEqual((refused.exception.code, refused.exception.details["reason"], filtered),
                                 ("E_CANDIDATE_INVALID", "sensitive_output", {"sensitive_output": 1}))
