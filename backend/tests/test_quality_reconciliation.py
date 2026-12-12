"""统计对账回执、质量复算、原因勘误与质量签收的契约测试。

覆盖的核心口径：
* 2 行报告，其中 1 行失败并同时违反 R4、R7：失败行=1，规则原因=2；
* 迟到补写与复算冲突时，只有统计对账回执能确认分母和规则失败条数；
* 复算中断、只有一条原因时不能确认统计；
* 自动续办与人工签收相遇时只发布一笔有效签收；
* 原因勘误只调整原因清单，不改变原报告行数。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

_TEMP = tempfile.mkdtemp(prefix="quality-test-")
os.environ["WORKBENCH_DB"] = str(Path(_TEMP) / "workbench.sqlite3")

from app.seed import SEED_ROWS  # noqa: E402
from app.services import service_for  # noqa: E402
from app.store import store  # noqa: E402


def reset_store() -> None:
    with store.edit("__reset__"):
        pass
    with store.connect() as db:
        db.execute("DELETE FROM modules")
        db.executemany(
            "INSERT INTO modules VALUES (?,?)",
            [
                (name, json.dumps(rows, ensure_ascii=False))
                for name, rows in SEED_ROWS.items()
            ],
        )


def r4_r7_results() -> list[dict]:
    """两行：第 1 行通过；第 2 行失败且同时违反 R4、R7。"""
    return [
        {"row_index": 1, "passed": True, "issues": []},
        {
            "row_index": 2,
            "passed": False,
            "issues": [
                {"rule_name": "R4", "check_type": "range", "field": "金额"},
                {"rule_name": "R7", "check_type": "not_null", "field": "币种"},
            ],
        },
    ]


class QualityReconciliationTests(unittest.TestCase):
    def setUp(self):
        reset_store()
        self.report = service_for("report")
        self.anomaly = service_for("anomaly")
        self.reconciliation = service_for("reconciliation")
        self.signoff = service_for("signoff")
        self.quality = service_for("quality")

    # ---------------------------------------------------------------- helpers
    def _make_report(self) -> tuple[dict, dict]:
        results = r4_r7_results()
        report = self.report.generate_pipeline_report("task-1", results)
        # 与管道顺序一致：先写异常明细，再固定历史回执。
        self.anomaly.record_pipeline_anomalies(str(report["report"]["id"]), results)
        receipt = self.reconciliation.issue_historical(
            report["report"]["id"], results)
        return report, receipt["receipt"]

    def _write_anomaly(self, report_id, row, rule):
        return self.anomaly.record_reason(
            report_id, row=row, rule=rule, field="字段", check_type="range")

    def _withdraw_anomaly(self, report_id, rule):
        """撤回某条异常记录，模拟该原因“尚未写入”。"""
        for row in store.rows("anomaly"):
            if (str(row.get("报告编号")) == str(report_id)
                    and str(row.get("规则")) == rule
                    and row.get("status") != "已撤回"):
                with store.edit("anomaly"):
                    for current in store.rows("anomaly"):
                        if current.get("id") == row.get("id"):
                            current["status"] = "已撤回"

    # ------------------------------------------------------------ 行数口径
    def test_one_failed_row_with_two_rules_is_one_row(self):
        report, receipt = self._make_report()
        self.assertEqual(report["total"], 2)
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["rule_failure_count"], 2)
        self.assertEqual(receipt["校验行数"], "2")
        self.assertEqual(receipt["通过行数"], "1")
        self.assertEqual(receipt["失败行数"], "1")
        self.assertEqual(receipt["规则失败条数"], "2")
        self.assertIn("R4@2", receipt["原因清单"])
        self.assertIn("R7@2", receipt["原因清单"])

        stats = self.quality.compute_report_quality(report["report"]["id"])
        self.assertEqual(stats["pass_rate"], 50.0)
        self.assertEqual(stats["anomaly_rate"], 50.0)
        self.assertEqual(stats["rule_failure_count"], 2)

    def test_historical_receipt_keeps_two_reasons_when_one_is_late(self):
        report, receipt = self._make_report()
        report_id = report["report"]["id"]
        # 历史回执出具时两条原因都已写入；之后 R7 迟到补写被撤回观察。
        self._withdraw_anomaly(report_id, "R7")

        historical = self.reconciliation.receipts_for(report_id)[0]
        # 回执快照仍是两条原因，迟到补写不会把统计改成一条。
        self.assertEqual(historical["规则失败条数"], "2")
        self.assertEqual(historical["写入状态"], {"已写入": 2, "待补写": 0})
        # 读取期附注如实显示当前只写入了一条。
        self.assertEqual(historical["当前写入状态"], {"已写入": 1, "待补写": 1})
        self.assertEqual(historical["当前待补写原因"], "R7@2")

    # ------------------------------------------------------------ 复算边界
    def test_recompute_with_only_one_reason_cannot_confirm(self):
        report, receipt = self._make_report()
        report_id = report["report"]["id"]
        self._withdraw_anomaly(report_id, "R7")

        result = self.reconciliation.request_recompute(
            report_id, request_id="REQ-1")
        self.assertTrue(result["ok"])
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["receipt"]["回执状态"], "未齐")
        self.assertIn("R7@2", result["receipt"]["待补写原因"])

        signoff = self.reconciliation.resolve_for_signoff(
            report_id, receipt_id=result["receipt"]["id"])
        self.assertFalse(signoff["ok"])
        self.assertEqual(self.signoff.valid_signoffs(report_id), [])

    def test_new_failure_from_reverify_does_not_join_old_report(self):
        report, receipt = self._make_report()
        report_id = report["report"]["id"]
        self._write_anomaly(report_id, 2, "R4")
        self._write_anomaly(report_id, 2, "R7")
        # 另一次实际复验产生的失败行（不在原报告基线上）。
        self._write_anomaly(report_id, 3, "R5")

        result = self.reconciliation.request_recompute(
            report_id,
            request_id="REQ-2",
            # 即使调用方把复验结果传进来，旧报告也不会采用。
            rule_results=[
                {"row_index": 1, "passed": True, "issues": []},
                {"row_index": 2, "passed": False, "issues": [
                    {"rule_name": "R4", "check_type": "range", "field": "金额"},
                    {"rule_name": "R7", "check_type": "not_null", "field": "币种"},
                ]},
                {"row_index": 3, "passed": False, "issues": [
                    {"rule_name": "R5", "check_type": "range", "field": "数量"},
                ]},
            ],
        )
        self.assertTrue(result["confirmed"])
        receipt_row = result["receipt"]
        self.assertEqual(receipt_row["校验行数"], "2")
        self.assertEqual(receipt_row["失败行数"], "1")
        self.assertEqual(receipt_row["规则失败条数"], "2")
        self.assertNotIn("R5", receipt_row["原因清单"])
        self.assertIn("R5@3", receipt_row["外来原因清单"])

    def test_durable_recompute_resumes_before_signoff_handback(self):
        report, receipt = self._make_report()
        report_id = report["report"]["id"]
        self._withdraw_anomaly(report_id, "R7")

        first = self.reconciliation.request_recompute(
            report_id, request_id="REQ-RESUME")
        self.assertFalse(first["confirmed"])
        original_id = first["receipt"]["id"]

        # 再次提交同一请求：返回原回执，不新开一轮。
        again = self.reconciliation.request_recompute(
            report_id, request_id="REQ-RESUME")
        self.assertTrue(again["already"])
        self.assertEqual(again["receipt"]["id"], original_id)

        # R7 终于写入后，由签收请求恢复执行并办结。
        self._write_anomaly(report_id, 2, "R7")
        resolved = self.reconciliation.resolve_for_signoff(
            report_id, request_id="REQ-RESUME")
        self.assertTrue(resolved["ok"])
        self.assertTrue(resolved["resumed"])
        self.assertEqual(resolved["receipt"]["id"], original_id)
        self.assertEqual(resolved["receipt"]["回执状态"], "已完成")
        self.assertEqual(resolved["receipt"]["规则失败条数"], "2")

    def test_signoff_entry_runs_last_recompute_after_incomplete_hint(self):
        report, receipt = self._make_report()
        report_id = report["report"]["id"]
        self._withdraw_anomaly(report_id, "R7")
        first = self.reconciliation.request_recompute(
            report_id, request_id="REQ-HINT")
        self.assertFalse(first["confirmed"])

        # R7 写入后，不再显式递交回执，由签收入口找到未办结的复算并办结。
        self._write_anomaly(report_id, 2, "R7")
        resolved = self.reconciliation.resolve_for_signoff(
            report_id, request_id="SIGN-HINT")
        self.assertTrue(resolved["ok"])
        self.assertTrue(resolved["resumed"])
        self.assertEqual(resolved["receipt"]["id"], first["receipt"]["id"])
        self.assertEqual(resolved["receipt"]["回执状态"], "已完成")

        result = self.signoff.issue(
            report_id=report_id, receipt=resolved["receipt"],
            request_id="SIGN-HINT", operator="值班员")
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.signoff.valid_signoffs(report_id)), 1)

    # -------------------------------------------------------------- 签收
    def test_signoff_with_original_receipt_then_both_reasons_written(self):
        report, receipt = self._make_report()
        report_id = report["report"]["id"]

        signed = self.signoff.issue(
            report_id=report_id, receipt=receipt,
            request_id="SIGN-1", operator="值班员")
        self.assertTrue(signed["ok"])
        self.assertFalse(signed["already"])
        self.assertEqual(signed["signoff"]["总校验量"], "2")
        self.assertEqual(signed["signoff"]["规则失败条数"], "2")

        self._write_anomaly(report_id, 2, "R4")
        self._write_anomaly(report_id, 2, "R7")
        checked = self.reconciliation.recheck(report_id)
        self.assertTrue(checked["consistent"])
        self.assertEqual(checked["rows"]["checked_rows"], 2)
        self.assertEqual(checked["rows"]["passed_rows"], 1)
        self.assertEqual(checked["rows"]["failed_rows"], 1)
        self.assertEqual(checked["rule_failure_count"], 2)
        self.assertIn("2行中1行通过", checked["conclusion"])

    def test_auto_and_manual_signoff_publish_one_valid_signoff(self):
        report, receipt = self._make_report()
        report_id = report["report"]["id"]
        first = self.signoff.issue(
            report_id=report_id, receipt=receipt,
            request_id="SIGN-SAME", operator="auto", auto=True)
        second = self.signoff.issue(
            report_id=report_id, receipt=receipt,
            request_id="SIGN-SAME", operator="值班员")
        self.assertFalse(first["already"])
        self.assertTrue(second["already"])
        self.assertEqual(first["signoff"]["id"], second["signoff"]["id"])
        self.assertEqual(len(self.signoff.valid_signoffs(report_id)), 1)

        # 不同请求但同一份回执，也不发布第二笔。
        third = self.signoff.issue(
            report_id=report_id, receipt=receipt,
            request_id="SIGN-OTHER", operator="值班员")
        self.assertTrue(third["already"])
        self.assertEqual(len(self.signoff.valid_signoffs(report_id)), 1)

    # -------------------------------------------------------------- 勘误
    def test_correction_keeps_rows_and_marks_duplicate_reason(self):
        report, receipt = self._make_report()
        report_id = report["report"]["id"]
        self._write_anomaly(report_id, 2, "R4")
        self._write_anomaly(report_id, 2, "R7")

        corrected = self.reconciliation.issue_correction(
            report_id, duplicate_reasons=["R7"], basis="重复采集")
        self.assertTrue(corrected["ok"])
        correction = corrected["receipt"]
        self.assertEqual(correction["回执类型"], "勘误")
        self.assertEqual(correction["校验行数"], "2")
        self.assertEqual(correction["通过行数"], "1")
        self.assertEqual(correction["失败行数"], "1")
        self.assertEqual(correction["规则失败条数"], "1")
        self.assertIn("R4@2", correction["原因清单"])
        self.assertNotIn("R7@2", correction["原因清单"])
        self.assertEqual(correction["原回执编号"], str(receipt["id"]))

        receipts = self.reconciliation.receipts_for(report_id)
        historical = next(row for row in receipts if row["回执类型"] == "历史")
        self.assertEqual(historical["规则失败条数"], "2")
        self.assertIn("R7@2", historical["原因清单"])

        detail = self.reconciliation.report_detail(report_id)
        self.assertEqual(detail["report"]["行数口径"]["校验行数"], 2)
        self.assertEqual(detail["report"]["归因口径"]["有效原因"], "R4@2")
        invalidated = [r["原因键"] for r in detail["invalidated_reasons"]]
        self.assertEqual(invalidated, ["R7@2"])
        self.assertEqual(
            {r["原因键"] for r in detail["effective_reasons"]}, {"R4@2"})
        self.assertEqual(detail["current_receipt"]["id"], correction["id"])
        self.assertEqual(detail["historical_receipt"]["id"], receipt["id"])

    def test_correction_cannot_invent_reason(self):
        report, _ = self._make_report()
        result = self.reconciliation.issue_correction(
            report["report"]["id"], duplicate_reasons=["R9"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["unmatched"], ["R9"])


if __name__ == "__main__":
    unittest.main()
