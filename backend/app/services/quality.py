"""质量统计领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用；
管道路由：quality(质量统计) 汇总通过率/异常率。

行数与归因统一交给 ``app.services.counting`` 和统计对账回执：
通过率的分母永远是实际校验行数，规则失败条数单独给出，
不会把同一失败行上的 R4、R7 当成两行。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import counting
from app.store import store


class QualityService(BaseModuleService):
    MODULE = "quality"
    ENTITY = "质量统计"
    OPERATION_TERM = "确认统计"
    ACTION_HOLD = None
    LIST_FIELDS = ["统计周期", "总校验量", "通过率", "异常率", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["统计周期", "总校验量", "通过率"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认统计": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def aggregate_pipeline_stats(self) -> dict[str, Any]:
        """汇总全部管道执行的质量统计：通过率、异常率、隔离率。

        旧报告若计数字段不是数字，保持原行为：跳过该报告，不猜测行数。
        """
        all_reports = store.rows("report")
        # 保持既有行为：各计数字段分别取可解析的数字，非数字字段不猜行数。
        total_checked = sum(
            counting.as_count(report.get("校验行数"), 0) or 0
            for report in all_reports
            if counting.as_count(report.get("校验行数")) is not None
        )
        total_passed = sum(
            counting.as_count(report.get("通过行数"), 0) or 0
            for report in all_reports
            if counting.as_count(report.get("通过行数")) is not None
        )
        total_failed = sum(
            counting.as_count(report.get("异常行数"), 0) or 0
            for report in all_reports
            if counting.as_count(report.get("异常行数")) is not None
        )
        total_rule_failures = sum(
            counting.as_count(report.get("规则失败条数"), 0) or 0
            for report in all_reports
            if counting.as_count(report.get("校验行数")) is not None
        )
        pass_rate, anomaly_rate = counting.rates(
            total_checked, total_passed, total_failed)

        all_tasks = store.rows("task")
        anomaly_records = store.rows("anomaly")
        quarantine_records = [
            r for r in store.rows("quarantine") if r.get("status") == "已确认"
        ]

        return {
            "total_tasks": len(all_tasks),
            "total_reports": len(all_reports),
            "counted_reports": sum(
                1 for report in all_reports
                if counting.as_count(report.get("校验行数")) is not None
            ),
            "total_checked_rows": total_checked,
            "total_passed_rows": total_passed,
            "total_failed_rows": total_failed,
            "total_rule_failures": total_rule_failures,
            "total_anomalies": len(anomaly_records),
            "quarantined_tasks": len(quarantine_records),
            "pass_rate_percent": pass_rate,
            "anomaly_rate_percent": anomaly_rate,
            "row_basis": "实际校验行数",
            "reason_basis": "规则原因条数",
        }

    def compute_report_quality(self, report_id: int) -> dict[str, Any]:
        """按实际校验行数计算单个报告的通过率和异常率。"""
        report = store.find("report", report_id)
        if report is None:
            return {"report_id": report_id, "found": False}
        metrics = counting.row_metrics(report)
        pass_rate, anomaly_rate = counting.rates(
            metrics["checked_rows"], metrics["passed_rows"], metrics["failed_rows"])
        anomalies = [
            a for a in store.rows("anomaly")
            if str(a.get("报告编号")) == str(report_id)
        ]
        return {
            "report": report,
            "total": metrics["checked_rows"],
            "passed": metrics["passed_rows"],
            "failed": metrics["failed_rows"],
            "pass_rate": pass_rate,
            "anomaly_rate": anomaly_rate,
            "rule_failure_count": counting.as_count(report.get("规则失败条数"), 0),
            "anomaly_count": len(anomalies),
            "row_basis": "实际校验行数",
            "found": True,
        }

    def compute_receipt_quality(self, receipt: dict[str, Any]) -> dict[str, Any]:
        """按对账回执复算质量数据；这是质量统计唯一认可的复算口径。"""
        checked = counting.as_count(receipt.get("校验行数"), 0) or 0
        passed = counting.as_count(receipt.get("通过行数"), 0) or 0
        failed = counting.as_count(receipt.get("失败行数"), 0) or 0
        pass_rate, anomaly_rate = counting.rates(checked, passed, failed)
        return {
            "receipt_id": receipt.get("id"),
            "receipt_type": receipt.get("回执类型"),
            "receipt_state": receipt.get("回执状态"),
            "total": checked,
            "passed": passed,
            "failed": failed,
            "rule_failure_count": counting.as_count(receipt.get("规则失败条数"), 0),
            "pass_rate": pass_rate,
            "anomaly_rate": anomaly_rate,
            "reason_list": receipt.get("原因清单", ""),
            "row_basis": "实际校验行数",
            "confirmed": receipt.get("回执状态") == "已完成",
        }
