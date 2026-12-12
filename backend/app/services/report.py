"""校验报告领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用；
管道路由：report(生成校验报告) → 汇总规则执行结果。

报告只登记“行数”口径：校验行数 = 逐行结果数，通过行数 / 失败行数按行计。
一行同时违反 R4、R7 时，失败行只加一；R4、R7 作为两条规则原因登记在报告
的 ``原因明细`` 中，由统计对账回执统一解释，不会算成两行。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import counting
from app.store import store


class ReportService(BaseModuleService):
    MODULE = "report"
    ENTITY = "校验报告"
    OPERATION_TERM = "签收报告"
    ACTION_HOLD = None
    LIST_FIELDS = ["任务编号", "校验行数", "通过行数", "异常行数", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["任务编号", "校验行数", "通过行数"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"签收报告": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def generate_pipeline_report(
        self, task_ref: str, rule_results: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """根据管道规则执行结果生成校验报告。"""
        summary = counting.summarize_rule_results(rule_results)
        total = summary["checked_rows"]
        passed = summary["passed_rows"]
        failed = summary["failed_rows"]
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            report = {
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "任务编号": task_ref,
                "校验行数": str(total),
                "通过行数": str(passed),
                "异常行数": str(failed),
                "规则失败条数": str(summary["rule_failure_count"]),
                "原因明细": [dict(reason) for reason in summary["reasons"]],
                "登记编号": f"RPT-{task_ref}",
                "负责人": "pipeline",
                "生效版本": "1.0",
                "附注": (
                    f"管道生成: 通过{passed}/{total}行，"
                    f"失败{failed}行，规则原因{summary['rule_failure_count']}条"
                ),
                "status": "已确认",
                "pending": False,
                "abnormal": failed > 0,
            }
            rows.append(report)
            return {
                "ok": True,
                "report": report,
                "passed": passed,
                "failed": failed,
                "total": total,
                "rule_failure_count": summary["rule_failure_count"],
            }
