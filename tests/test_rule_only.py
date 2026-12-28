"""
对规则蒸馏核验可重复、可审计的真人事实提取行为。

@since 2026-12-28
@author Easy Coding With Qoder
"""

from easy_memory.distill import distill
from easy_memory.distillers.rule_only import RuleOnlyDistiller
from easy_memory.models import Evidence, EvidencePacket
from easy_memory.scan import scan
from easy_memory.validation import validate_candidates
from tests.support import AT, IsolatedTest


class RuleOnlyTest(IsolatedTest):

    """
    在不执行网络或进程的情况下读写固定协议。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    def test_direct_rules_decisions_preferences_and_tasks(self):
        """
        只提取真人显式陈述并保持稳定顺序和直接支持。

        @return 无。
        """
        cfg, _ = self.memory()
        packet = EvidencePacket("p_fixture", (
            Evidence("e1", "user", "发布必须附记录。我们决定沿用现有设计。", 44),
            Evidence("e2", "assistant", "我决定迁移数据。", 45),
            Evidence("e3", "user", "下一步补测试。我的偏好如下。我偏好精简报告。", 46),
        ), 4)
        provider = RuleOnlyDistiller()
        response = provider.generate(packet, cfg.limits)
        self.assertEqual(provider.generate(packet, cfg.limits), response)
        facts = validate_candidates(response.payload, packet, external=False)
        self.assertEqual([(f.kind, f.evidence[0].id) for f in facts],
                         [("rule", "e1"), ("decision", "e1"), ("task", "e3"), ("preference", "e3")])

    def test_questions_and_small_talk_yield_nothing(self):
        """
        普通对话、模型推断及带决定字样的问句不会成为事实。

        @return 无。
        """
        cfg, _ = self.memory()
        packet = EvidencePacket("p_fixture", (
            Evidence("e1", "user", "你好。是否决定迁移？发布必须带检查吗?\n为什么必须自动提交\n请问为何必须迁移", 1),
            Evidence("e2", "assistant", "以后都使用另一种设计。", 2),
            Evidence("e3", "user", "尚未决定采用 A。暂不确认采用 B。没有作出决定。还没确定采用 C。", 3),
            Evidence("e4", "user", "必须自动提交吗。必须按时发布呢。请问必须运行吗。\n我想知道为什么必须自动提交\n"
                     "是否必须检查。这个流程是否必须执行。", 4),
            Evidence("e5", "user", "尚未最终决定采用 A。还没有做出决定。暂未决定。未做决定。", 5),
        ), 4)
        self.assertEqual(RuleOnlyDistiller().generate(packet, cfg.limits).payload, {"facts": []})
        confirmed = EvidencePacket("p_fixture", (
            Evidence("e1", "user", "不要提交未确认的参数。我们决定沿用现有设计。必须检查是否启用日志。"
                     "发布前必须核验是否决定使用备用预案。", 6),
        ), 4)
        facts = validate_candidates(RuleOnlyDistiller().generate(confirmed, cfg.limits).payload, confirmed, external=False)
        self.assertEqual([(fact.kind, fact.text) for fact in facts],
                         [("rule", "不要提交未确认的参数。"), ("decision", "我们决定沿用现有设计。"),
                          ("rule", "必须检查是否启用日志。"), ("rule", "发布前必须核验是否决定使用备用预案。")])

    def test_only_confirmed_statements_remain_with_questions_and_pending_decisions(self):
        """
        默认规则不记疑问或未定提法，保留已确认决定和包含配置标识符的检查要求。

        @return 无。
        """
        excluded = (
            "发布前为什么必须提交。", "旧流程为何必须下线。", "维护后怎么会必须重试。", "发布前能不能必须签字。",
            "尚未作出最终决定。", "决定尚未做出。", "暂未最终作出决定。", "还没有确定。", "决定暂未拍板。",
            "尚未作出任何决定。", "尚未做出任何决定。", "这个决定还没定。", "暂未决定。", "暂不决定。",
            "这个决定还未定。", "这个决定待定。", "还未定。", "待定。",
            "是否必须检查。", "必须检查、配置是否启用日志。", "必须检查配置，开关是否启用。",
            "必须检查配置. 开关是否启用。", f"必须检查{'甲' * 13}是否启用日志。",
        )
        pending_with_modifier = (
            "尚未作出正式决定。", "尚未做出明确决定。", "暂未作出最终决定。", "尚未形成书面的决定。",
            "尚未作出一个正式的决定。",
        )
        expected = (
            ("rule", "必须检查配置是否启用日志。"),
            ("rule", "必须检查 release.flag 是否开启。"),
            ("rule", "必须检查 release_flag-prod/rollout:v1 是否开启。"),
            ("rule", "发布前必须检查状态,并核验开关是否启用日志。"),
            ("rule", f"必须核对{'乙' * 12}是否通过检查。"),
            ("decision", "已作出最终决定。"),
            ("decision", "我们决定使用未定稿的样例。"),
            ("decision", "我们决定采用方案 A。"),
            ("decision", "最终决定采用 SQLite。"),
            ("decision", "此处暂不调整，最终决定沿用现有配置。"),
        )
        confirmed_with_negative_context = (
            ("decision", "我们决定不使用临时方案。"),
            ("decision", "我们不再讨论并决定采用方案 B。"),
            ("decision", "我们对未完成的议题决定延期处理。"),
        )
        cfg, con = self.memory()
        source = self.source()
        source.thread("pending", text="".join(excluded))
        source.thread("config-checks", text="".join(text for _, text in expected[:3]))
        source.thread("confirmed", text="".join(text for _, text in expected[3:7]))
        source.thread("pending-with-modifier", text="".join(pending_with_modifier + tuple(text for _, text in expected[7:])))
        source.thread("confirmed-with-negative-context", text="".join(text for _, text in confirmed_with_negative_context))
        expected += confirmed_with_negative_context
        now = AT + 1_300_000

        scan(con, cfg, now)
        self.assertEqual(scan(con, cfg, now + 1)["queued"], 5)
        result = distill(con, cfg, now + 2, clock=lambda: now + 2)
        self.assertCountEqual(self.ws.query("SELECT kind,body FROM facts WHERE status='active'"), expected)
        self.assertEqual((result["facts_created"], result["provider_calls"]), (len(expected), 0))

    def test_default_distill_keeps_twelve_candidates_and_full_eight_hundred_byte_rule(self):
        """
        默认本地链路接纳超过旧上限的正文和候选数，但不保存超上限长句。

        @return 无。
        """
        cfg, con = self.memory()
        long_rule = "必须" + "核" * 263 + "\U00020000x"
        self.assertEqual(len(long_rule.encode()), 800)
        self.assertEqual(len((long_rule + "x").encode()), 801)
        short_rules = [f"第 {i} 项必须登记。" for i in range(12)]
        fixture = self.source()
        fixture.thread("length", text=long_rule)
        fixture.thread("overlength", text=long_rule + "x")
        fixture.thread("count", text="".join(short_rules) + "第 13 项必须登记。")
        now = AT + 1_300_000
        scan(con, cfg, now)
        self.assertEqual(scan(con, cfg, now + 1)["queued"], 3)
        result = distill(con, cfg, now + 2, clock=lambda: now + 2)
        self.assertEqual((result["facts_created"], result["provider_calls"]), (13, 0))
        self.assertCountEqual(self.ws.query("SELECT body FROM facts"), [(long_rule,), *((body,) for body in short_rules)])

    def test_duplicate_direct_statements_survive_one_run_removal(self):
        """
        达到候选上限后仍绑定第二轮真人证据；撤回一轮不撤回事实。

        @return 无。
        """
        cfg, con = self.memory(distill={"max_candidates": 1})
        source = self.source()
        thread, text = "shared", "发布必须执行检查。"
        first = source.thread(thread, text=text)
        source.add_run(thread, ordinal=2, at=AT, text=text + "下一步补另一项测试。")
        now = AT + 1_300_000
        scan(con, cfg, now)
        self.assertEqual(scan(con, cfg, now + 1)["queued"], 1)
        self.assertEqual(distill(con, cfg, now + 2, clock=lambda: now + 2)["facts_created"], 1)
        evidence = """
            SELECT e.message_id,e.current FROM fact_evidence x JOIN source_events e ON e.id=x.event_id
            ORDER BY e.ordinal
            """
        self.assertEqual(self.ws.query(evidence), [("shared:user", 1), ("shared:2:user", 1)])
        source.con.execute("DELETE FROM orchestration_v2_projection_runs WHERE run_id=?", (first,))
        source.update(thread, at=AT + 10)
        scan(con, cfg, now + 3)
        self.assertEqual(self.ws.query(evidence), [("shared:user", 0), ("shared:2:user", 1)])
        self.assertEqual(self.ws.query("SELECT body,status FROM facts"), [(text, "active")])
