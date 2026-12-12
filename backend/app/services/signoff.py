"""质量签收领域服务：把“统计对账回执”落实为一笔可追溯的质量签收。

同一签收请求只允许产生一笔有效签收：自动续办和人工办理相遇时，
后到的一方返回已经发布的那一笔，而不是再发一笔。
"""
from __future__ import annotations

import time
from typing import Any

from app.services.base import BaseModuleService
from app.services import counting
from app.store import store


class SignoffService(BaseModuleService):
    MODULE = "signoff"
    ENTITY = "质量签收"
    OPERATION_TERM = "确认签收"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "报告编号", "回执编号", "请求编号", "总校验量", "通过率", "异常率",
        "登记编号", "负责人", "生效版本", "附注",
    ]
    REQUIRED_FIELDS = ["报告编号", "回执编号"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认签收": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """质量签收只能凭对账回执签发，不接受通用登记。"""
        return None, ["质量签收必须凭统计对账回执签发，不能直接登记"]

    def valid_signoffs(self, report_id: Any) -> list[dict[str, Any]]:
        """某报告当前有效的质量签收（撤回的不算）。"""
        return [
            row for row in store.rows(self.MODULE)
            if str(row.get("报告编号")) == str(report_id)
            and row.get("status") != "已撤回"
        ]

    def issue(
        self,
        *,
        report_id: Any,
        receipt: dict[str, Any],
        request_id: str | None = None,
        operator: str = "值班员",
        auto: bool = False,
        values: dict[str, Any] | None = None,
        remark: str = "",
    ) -> dict[str, Any]:
        """发布质量签收；同一请求或同一回执已有有效签收时直接返回原单。"""
        if receipt is None:
            return {"ok": False, "message": "缺少统计对账回执，不能签收"}
        if receipt.get("回执状态") != "已完成":
            return {
                "ok": False,
                "message": f"回执 {receipt.get('id')} 状态为{receipt.get('回执状态')}，不能签收",
                "receipt": receipt,
            }
        if receipt.get("status") == "已撤回":
            return {"ok": False, "message": "回执已撤回，不能签收"}

        request_key = str(request_id or "").strip()
        checked = counting.as_count(receipt.get("校验行数"), 0) or 0
        passed = counting.as_count(receipt.get("通过行数"), 0) or 0
        failed = counting.as_count(receipt.get("失败行数"), 0) or 0
        pass_rate, anomaly_rate = counting.rates(checked, passed, failed)
        payload = dict(values or {})

        # 去重与写入放在同一个写事务里：自动续办和人工办理相遇时，
        # 后到的事务会读到先到的那一笔并直接返回。
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            if request_key:
                existing = next(
                    (row for row in rows
                     if str(row.get("请求编号")) == request_key
                     and row.get("status") != "已撤回"),
                    None,
                )
                if existing is not None:
                    return {
                        "ok": True,
                        "signoff": existing,
                        "already": True,
                        "message": "同一签收请求已有有效签收，不重复发布",
                    }
            existing = next(
                (row for row in rows
                 if str(row.get("报告编号")) == str(report_id)
                 and str(row.get("回执编号")) == str(receipt.get("id"))
                 and row.get("status") != "已撤回"),
                None,
            )
            if existing is not None:
                return {
                    "ok": True,
                    "signoff": existing,
                    "already": True,
                    "message": "同一回执已有有效签收，不重复发布",
                }
            # 一份报告只保留一笔有效质量签收：自动续办换了一份回执时，
            # 也不能绕过人工已经办理的那一笔再发一笔。
            existing = next(
                (row for row in rows
                 if str(row.get("报告编号")) == str(report_id)
                 and row.get("status") != "已撤回"),
                None,
            )
            if existing is not None:
                return {
                    "ok": True,
                    "signoff": existing,
                    "already": True,
                    "message": "该报告已有有效质量签收，不重复发布",
                }

            entry = {
                "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
                "报告编号": str(report_id),
                "回执编号": str(receipt.get("id")),
                "回执类型": receipt.get("回执类型"),
                "请求编号": request_key,
                "统计周期": payload.get("统计周期", f"报告{report_id}"),
                "总校验量": str(checked),
                "通过率": payload.get("通过率", f"{pass_rate}%"),
                "异常率": payload.get("异常率", f"{anomaly_rate}%"),
                "失败行数": str(failed),
                "规则失败条数": str(receipt.get("规则失败条数", "0")),
                "原因清单": receipt.get("原因清单", ""),
                "登记编号": f"SIGN-{report_id}-{receipt.get('id')}",
                "负责人": operator,
                "生效版本": "1.0",
                "附注": remark or f"按回执{receipt.get('id')}签收：{receipt.get('原因清单', '')}",
                "status": "已确认",
                "pending": False,
                "abnormal": failed > 0,
                "自动续办": bool(auto),
                "签收时间": str(int(time.time())),
            }
            rows.append(entry)

        # 质量统计模块同步登记一笔，保持原有列表可查。
        with store.edit("quality"):
            quality_rows = store.rows("quality")
            quality_entry = {
                "id": max((int(row.get("id", 0)) for row in quality_rows), default=0) + 1,
                "统计周期": entry["统计周期"],
                "总校验量": entry["总校验量"],
                "通过率": entry["通过率"],
                "异常率": entry["异常率"],
                "登记编号": f"SIGN-{report_id}-{receipt.get('id')}",
                "负责人": operator,
                "生效版本": "1.0",
                "附注": entry["附注"],
                "报告编号": str(report_id),
                "回执编号": str(receipt.get("id")),
                "状态": "已签收",
                "status": "已确认",
                "pending": False,
                "abnormal": failed > 0,
            }
            quality_rows.append(quality_entry)
        entry["质量统计编号"] = quality_entry["id"]
        return {"ok": True, "signoff": entry, "already": False}
