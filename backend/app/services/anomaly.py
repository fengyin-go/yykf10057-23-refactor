"""异常明细领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用；
管道路由：anomaly(异常明细) ← 校验失败行记录。

异常明细按“规则原因条数”登记：一行同时违反 R4、R7 会产生两条异常记录，
但它们的行号相同，行数统计仍是一行失败。原因标识由共用口径统一提取，
重复采集的同一原因会被识别为重复记录，而不是新的失败行。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import counting
from app.store import store


class AnomalyService(BaseModuleService):
    MODULE = "anomaly"
    ENTITY = "异常明细"
    OPERATION_TERM = "确认异常"
    ACTION_HOLD = None
    LIST_FIELDS = ["报告编号", "行号", "字段名", "异常原因", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["报告编号", "行号", "字段名"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认异常": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def record_pipeline_anomalies(
        self, report_ref: str, rule_results: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """将管道执行失败行记录为异常明细（每条规则原因一行记录）。"""
        summary = counting.summarize_rule_results(rule_results)
        anomalies = []
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            for result in rule_results:
                if result.get("passed"):
                    continue
                for issue in result.get("issues", []):
                    reason = counting.reason_from_pipeline_issue(result, issue)
                    anomaly = {
                        "id": next_id,
                        "报告编号": report_ref,
                        "行号": reason["行号"],
                        "字段名": reason["字段"],
                        "异常原因": (
                            f"规则[{reason['规则']}]校验失败: {reason['校验类型']}"
                        ),
                        "规则": reason["规则"],
                        "原因键": reason["原因键"],
                        "登记编号": f"ANOM-{report_ref}-{next_id}",
                        "负责人": "pipeline",
                        "生效版本": "1.0",
                        "附注": "",
                        "status": "已确认",
                        "pending": False,
                        "abnormal": True,
                    }
                    anomalies.append(anomaly)
                    rows.append(anomaly)
                    next_id += 1
        return {
            "ok": True,
            "count": len(anomalies),
            "rule_failure_count": summary["rule_failure_count"],
            "failed_rows": summary["failed_rows"],
            "anomalies": anomalies,
        }

    def record_reason(
        self,
        report_ref: str,
        *,
        row: Any,
        rule: Any,
        field: Any = "",
        check_type: str = "",
        remark: str = "",
    ) -> dict[str, Any]:
        """补写一条规则原因（迟到补写或复验采集），与管道记录共用同一原因键。"""
        reason = counting.reason_from_pipeline_issue(
            {"row_index": row},
            {"rule_name": rule, "field": field, "check_type": check_type},
        )
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            next_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            entry = {
                "id": next_id,
                "报告编号": str(report_ref),
                "行号": reason["行号"],
                "字段名": str(field or ""),
                "异常原因": (
                    f"规则[{reason['规则']}]校验失败: {check_type}"
                    if check_type else f"规则[{reason['规则']}]校验失败"
                ),
                "规则": reason["规则"],
                "原因键": reason["原因键"],
                "登记编号": f"ANOM-{report_ref}-{next_id}",
                "负责人": "pipeline",
                "生效版本": "1.0",
                "附注": str(remark or ""),
                "status": "已确认",
                "pending": False,
                "abnormal": True,
            }
            rows.append(entry)
        return {"ok": True, "anomaly": entry}
