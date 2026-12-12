"""统计对账回执领域服务。

一份回执把“这一轮统计的分母、失败行、规则失败条数、原因清单”固定下来，
供校验报告、异常明细和质量复算共同读取：

* 分母永远取校验报告的实际校验行数；
* 失败行按行计，一行违反 R4、R7 只算一个失败行；
* 规则失败条数按原因计，R4、R7 是两个原因，但不会变成两行；
* 回执只追加、不改写，历史回执与勘误回执各自独立可追溯。
"""
from __future__ import annotations

import time
from typing import Any, Iterable

from app.services.base import BaseModuleService
from app.services import counting
from app.store import store


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _reason_keys(reasons: Iterable[dict[str, Any]]) -> list[str]:
    return [str(reason.get("原因键")) for reason in reasons if reason.get("原因键")]


def _reason_labels(reasons: Iterable[dict[str, Any]]) -> str:
    return "、".join(_reason_keys(reasons)) or "无"


def _plain_reasons(reasons: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """复制原因清单并去掉读取期附注，避免把“当前写入”写进新回执快照。"""
    cleaned = []
    for reason in reasons:
        item = {
            key: value for key, value in dict(reason).items()
            if key not in ("当前写入",)
        }
        cleaned.append(item)
    return cleaned


class ReconciliationService(BaseModuleService):
    MODULE = "reconciliation"
    ENTITY = "统计对账回执"
    OPERATION_TERM = "确认回执"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "报告编号", "任务编号", "回执类型", "回执状态", "对账轮次",
        "校验行数", "通过行数", "失败行数", "规则失败条数",
        "原因清单", "失效依据", "原回执编号", "请求编号",
        "登记编号", "负责人", "生效版本", "附注",
    ]
    REQUIRED_FIELDS = ["报告编号", "回执类型"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认回执": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------ 查询
    def create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """回执只能由签发动作产生，不接受通用登记，避免伪造统计口径。"""
        return None, ["回执由统计对账动作签发，不能直接登记"]

    def receipts_for(self, report_id: Any) -> list[dict[str, Any]]:
        """按编号顺序返回某报告的全部回执（历史、复算、勘误都保留）。

        回执本身是出具时的快照；读取时额外附上“当前写入状态”，
        用于观察迟到补写，但不会改写历史回执的原因清单或条数。
        """
        receipts = [
            row for row in store.rows(self.MODULE)
            if str(row.get("报告编号")) == str(report_id)
        ]
        return [self._annotate_writes(receipt) for receipt in receipts]

    def _annotate_writes(self, receipt: dict[str, Any]) -> dict[str, Any]:
        current = counting.merge_reasons(
            self._anomaly_reasons(receipt.get("报告编号")))
        current_keys = set(_reason_keys(current))
        reasons = [dict(reason) for reason in receipt.get("原因明细", [])]
        for reason in reasons:
            reason["当前写入"] = str(reason.get("原因键")) in current_keys
        written = sum(1 for reason in reasons if reason["当前写入"])
        annotated = dict(receipt, 原因明细=reasons)
        annotated["当前写入状态"] = {
            "已写入": written,
            "待补写": len(reasons) - written,
        }
        annotated["当前待补写原因"] = _reason_labels(
            reason for reason in reasons if not reason["当前写入"])
        return annotated

    def latest_receipt(
        self,
        report_id: Any,
        *,
        kinds: Iterable[str] | None = None,
        completed_only: bool = False,
        exclude_kinds: Iterable[str] | None = None,
    ) -> dict[str, Any] | None:
        rows = self.receipts_for(report_id)
        if kinds is not None:
            allowed = set(kinds)
            rows = [row for row in rows if row.get("回执类型") in allowed]
        if exclude_kinds is not None:
            excluded = set(exclude_kinds)
            rows = [row for row in rows if row.get("回执类型") not in excluded]
        if completed_only:
            rows = [row for row in rows if row.get("回执状态") == "已完成"]
        rows = [row for row in rows if row.get("status") != "已撤回"]
        return max(rows, key=lambda row: int(row.get("id", 0)), default=None)

    def latest_effective_receipt(self, report_id: Any) -> dict[str, Any] | None:
        """当前生效的回执：最近一份已办结的回执。

        勘误回执出具后它就是当前口径；若之后又按勘误基线完成了复算，
        以更晚的复算为准。未办结（未齐）的回执不覆盖已办结的回执。
        """
        completed = [
            row for row in self.receipts_for(report_id)
            if row.get("回执状态") == "已完成" and row.get("status") != "已撤回"
        ]
        return max(completed, key=lambda row: int(row.get("id", 0)), default=None)

    def latest_completed_receipt(
        self, report_id: Any, kinds: Iterable[str]
    ) -> dict[str, Any] | None:
        """指定类型中最近一份已办结的回执。"""
        allowed = set(kinds)
        completed = [
            row for row in self.receipts_for(report_id)
            if row.get("回执类型") in allowed
            and row.get("回执状态") == "已完成"
            and row.get("status") != "已撤回"
        ]
        return max(completed, key=lambda row: int(row.get("id", 0)), default=None)

    def latest_correction(self, report_id: Any) -> dict[str, Any] | None:
        """最近一份勘误回执，用于展示“哪项被勘误失效”。"""
        return self.latest_receipt(report_id, kinds=["勘误"], completed_only=True)

    # -------------------------------------------------------------- 内部口径
    def _report(self, report_id: Any) -> dict[str, Any] | None:
        return store.find("report", _as_int(report_id))

    def _anomaly_reasons(self, report_id: Any) -> list[dict[str, Any]]:
        return [
            counting.reason_from_anomaly(row)
            for row in store.rows("anomaly")
            if str(row.get("报告编号")) == str(report_id)
            and row.get("status") != "已撤回"
        ]

    def _baseline_reasons(
        self, report: dict[str, Any], source: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """取这一轮应参与统计的原因清单。

        优先级：指定回执 → 最新生效回执 → 报告生成时登记的归因明细。
        这就是“按对账回执重算历史报告”的边界：基线里没有的原因，
        即使来自另一次实际复验，也不会进入旧报告。
        """
        if source is not None:
            return _plain_reasons(source.get("原因明细", []))
        receipt = self.latest_effective_receipt(report.get("id"))
        if receipt is not None:
            return _plain_reasons(receipt.get("原因明细", []))
        reasons = report.get("原因明细")
        if isinstance(reasons, list):
            return [dict(reason) for reason in reasons]
        return []

    def _expected_rule_count(
        self, report: dict[str, Any], baseline: list[dict[str, Any]]
    ) -> int:
        """这一轮应有多少条规则原因。

        基线（历史回执 / 上一轮回执）已经固定了原因清单时，以基线为准：
        迟到补写不会把“两条原因”改成“一条”，也不会要求报告重新长出行数。
        """
        if baseline:
            return len(counting.merge_reasons(baseline))
        stored = counting.as_count(report.get("规则失败条数"))
        if stored is not None:
            return stored
        # 旧报告没有归因字段时，只能以报告失败行数作为下限。
        return counting.row_metrics(report)["failed_rows"]

    def _assemble(
        self,
        baseline: list[dict[str, Any]],
        report_id: Any,
    ) -> dict[str, Any]:
        """把基线原因与当前异常明细对齐，标出已写入、待补写和外来原因。"""
        baseline = counting.merge_reasons(baseline)
        current = counting.merge_reasons(self._anomaly_reasons(report_id))
        baseline_keys = set(_reason_keys(baseline))
        current_by_key = {str(reason.get("原因键")): reason for reason in current}

        reasons: list[dict[str, Any]] = []
        for reason in baseline:
            key = str(reason.get("原因键"))
            written = current_by_key.get(key)
            item = dict(reason, 状态="有效")
            if written is not None:
                item.update(
                    已写入=True,
                    写入状态="已写入",
                    异常记录编号=written.get("异常记录编号"),
                    重复记录数=written.get("重复记录数", 0),
                )
            else:
                item.update(已写入=False, 写入状态="待补写", 重复记录数=0)
            reasons.append(item)

        extras = [
            dict(reason, 状态="外来原因", 写入状态="已写入", 归属="复验新增")
            for key, reason in current_by_key.items()
            if key not in baseline_keys
        ]
        missing = [reason for reason in reasons if not reason.get("已写入")]
        written = [reason for reason in reasons if reason.get("已写入")]
        return {
            "reasons": reasons,
            "written": written,
            "missing": missing,
            "extras": extras,
            "duplicate_records": sum(
                int(reason.get("重复记录数", 0)) for reason in reasons
            ),
        }

    def _new_receipt(
        self,
        rows: list[dict[str, Any]],
        *,
        report: dict[str, Any],
        kind: str,
        state: str,
        metrics: dict[str, Any],
        reasons: list[dict[str, Any]],
        rule_count: int,
        **extra: Any,
    ) -> dict[str, Any]:
        receipt = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            "报告编号": str(report.get("id")),
            "任务编号": str(report.get("任务编号", "")),
            "回执类型": kind,
            "回执状态": state,
            "对账轮次": extra.pop("对账轮次", 1),
            "校验行数": str(metrics["checked_rows"]),
            "通过行数": str(metrics["passed_rows"]),
            "失败行数": str(metrics["failed_rows"]),
            "规则失败条数": str(rule_count),
            "原因清单": _reason_labels(reasons),
            "原因明细": reasons,
            "失效依据": extra.pop("失效依据", ""),
            "原回执编号": extra.pop("原回执编号", ""),
            "请求编号": extra.pop("请求编号", ""),
            "登记编号": f"RECN-{report.get('id')}-{kind}",
            "负责人": extra.pop("负责人", "quality"),
            "生效版本": "1.0",
            "附注": extra.pop("附注", ""),
            "status": "已确认" if state == "已完成" else "待确认",
            "pending": state != "已完成",
            "abnormal": metrics["failed_rows"] > 0,
            "创建时间": extra.pop("创建时间", str(int(time.time()))),
            "完成时间": extra.pop("完成时间", ""),
            "行数口径": "按实际校验行数",
            "归因口径": "按规则原因条数",
        }
        receipt.update(extra)
        rows.append(receipt)
        return receipt

    def _touch_report_receipt(self, report_id: Any, receipt: dict[str, Any]) -> None:
        """只在报告上登记最新回执编号，不改报告行数和原有归因。"""
        with store.edit("report"):
            for row in store.rows("report"):
                if str(row.get("id")) == str(report_id):
                    row["对账回执编号"] = receipt.get("id")
                    row["最新对账回执状态"] = receipt.get("回执状态")
                    break

    # ---------------------------------------------------------- 历史回执（生成）
    def issue_historical(
        self,
        report_ref: Any,
        rule_results: list[dict[str, Any]] | None = None,
        *,
        reasons: Iterable[dict[str, Any]] | None = None,
        operator: str = "pipeline",
    ) -> dict[str, Any]:
        """校验管道生成报告时固定一份历史回执。

        回执中的原因清单来自规则执行结果（报告侧输入），不依赖异常明细
        是否已经补写；迟到补写只会改变“写入状态”，不会改变原因条数。
        """
        report = self._report(report_ref)
        if report is None:
            return {"ok": False, "message": f"报告 {report_ref} 不存在"}
        existing = self.latest_receipt(report_ref, kinds=["历史"])
        if existing is not None:
            return {"ok": True, "receipt": existing, "already": True}

        metrics = counting.row_metrics(report)
        if rule_results is not None:
            summary = counting.summarize_rule_results(rule_results)
            baseline = summary["reasons"]
            expected_count = summary["rule_failure_count"]
        elif reasons is not None:
            baseline = counting.merge_reasons(reasons)
            expected_count = len(baseline)
            if not expected_count:
                expected_count = self._expected_rule_count(report, baseline)
        else:
            baseline = self._baseline_reasons(report)
            expected_count = self._expected_rule_count(report, baseline)

        assembled = self._assemble(baseline, report_ref)
        rule_count = expected_count
        complete = metrics["failed_rows"] == 0 or rule_count >= expected_count
        if metrics["failed_rows"] > 0 and rule_count == 0:
            complete = False

        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            receipt = self._new_receipt(
                rows,
                report=report,
                kind="历史",
                state="已完成" if complete else "未齐",
                metrics=metrics,
                reasons=assembled["reasons"],
                rule_count=rule_count,
                负责人=operator,
                附注=(
                    f"报告生成时固定：{metrics['checked_rows']} 行，"
                    f"{metrics['failed_rows']} 个失败行，{rule_count} 条规则原因"
                ),
                待补写原因=_reason_labels(assembled["missing"]),
                写入状态={
                    "已写入": len(assembled["written"]),
                    "待补写": len(assembled["missing"]),
                },
                行数校验={
                    "balanced": metrics["balanced"],
                    "equation": f"{metrics['passed_rows']}+{metrics['failed_rows']}="
                                f"{metrics['checked_rows']}",
                },
                来源={"报告": str(report.get("id")), "规则结果行数": metrics["checked_rows"]},
                重复采集记录=assembled["duplicate_records"],
                完成时间=str(int(time.time())) if complete else "",
            )
        self._touch_report_receipt(report_ref, receipt)
        return {"ok": True, "receipt": receipt, "already": False}

    # ------------------------------------------------------------ 质量复算
    def request_recompute(
        self,
        report_id: Any,
        *,
        request_id: str | None = None,
        operator: str = "值班员",
        auto: bool = False,
        resume: bool = False,
        resume_receipt_id: Any = None,
        rule_results: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """受理并执行一次质量复算。

        * 有持久受理的同一 ``request_id`` 时返回原回执；``resume=True`` 时
          继续办结，不另开第二轮；
        * ``resume_receipt_id`` 用于指定续办某一份已受理的回执（签收回交）；
        * 只读取历史回执基线和当前异常明细，``rule_results`` 中来自另一次
          实际复验的新失败不会进入旧报告；
        * 基线原因没有全部写入时回执保持“未齐”，不能用于确认统计。
        """
        report = self._report(report_id)
        if report is None:
            return {"ok": False, "message": f"报告 {report_id} 不存在"}

        # 明确忽略复验结果：旧报告只按回执基线和当前异常明细重算，
        # 另一次实际复验产生的新失败不能参与旧报告。
        del rule_results

        request_key = str(request_id or "").strip()
        report_key = str(report.get("id"))

        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            durable = None
            if resume_receipt_id is not None:
                durable = next(
                    (row for row in rows
                     if str(row.get("id")) == str(resume_receipt_id)
                     and str(row.get("报告编号")) == report_key
                     and row.get("回执类型") == "复算"
                     and row.get("status") != "已撤回"),
                    None,
                )
                if durable is None:
                    return {
                        "ok": False,
                        "message": f"复算回执 {resume_receipt_id} 不存在或不可续办",
                    }
                request_key = str(durable.get("请求编号") or request_key)
            elif request_key:
                durable = next(
                    (row for row in rows
                     if row.get("回执类型") == "复算"
                     and str(row.get("报告编号")) == report_key
                     and str(row.get("请求编号")) == request_key
                     and row.get("status") != "已撤回"),
                    None,
                )
            if durable is not None and not resume:
                return {
                    "ok": True,
                    "receipt": durable,
                    "confirmed": durable.get("回执状态") == "已完成",
                    "durable": True,
                    "already": True,
                    "message": "复算已持久受理，返回原回执",
                }

            baseline_source = None
            if durable is not None:
                history_id = durable.get("原回执编号")
                baseline_source = next(
                    (row for row in rows if str(row.get("id")) == str(history_id)),
                    None,
                )
            baseline = self._baseline_reasons(report, baseline_source)
            expected_count = self._expected_rule_count(report, baseline)
            metrics = counting.row_metrics(report)
            assembled = self._assemble(baseline, report_key)

            written_count = len(assembled["written"])
            complete = metrics["failed_rows"] == 0 or (
                expected_count > 0
                and written_count >= expected_count
                and not assembled["missing"]
            )
            if metrics["failed_rows"] == 0 and expected_count == 0:
                complete = True
            state = "已完成" if complete else "未齐"
            effective = assembled["reasons"]
            # 规则失败条数按基线原因计；未齐时另外记“已写入条数”，
            # 让回执能如实说明“两条原因里只写进了一条”。
            rule_count = len(counting.merge_reasons(effective))

            base_id = durable.get("原回执编号") if durable else (
                (self.latest_receipt(report_id, kinds=["历史"]) or {}).get("id")
            )
            if durable is not None:
                receipt = durable
                receipt.update({
                    "回执状态": state,
                    "校验行数": str(metrics["checked_rows"]),
                    "通过行数": str(metrics["passed_rows"]),
                    "失败行数": str(metrics["failed_rows"]),
                    "规则失败条数": str(rule_count),
                    "原因清单": _reason_labels(effective),
                    "原因明细": [
                        dict(reason, 状态="有效") for reason in effective
                    ],
                    "已写入原因条数": str(written_count),
                    "待补写原因": _reason_labels(assembled["missing"]),
                    "缺失原因": [
                        dict(reason) for reason in assembled["missing"]
                    ],
                    "外来原因清单": _reason_labels(assembled["extras"]),
                    "续办次数": int(receipt.get("续办次数", 0)) + 1,
                    "status": "已确认" if complete else "待确认",
                    "pending": not complete,
                    "完成时间": str(int(time.time())) if complete else "",
                })
            else:
                round_no = 1 + len([
                    row for row in rows
                    if row.get("回执类型") == "复算"
                    and str(row.get("报告编号")) == report_key
                ])
                receipt = self._new_receipt(
                    rows,
                    report=report,
                    kind="复算",
                    state=state,
                    metrics=metrics,
                    reasons=effective,
                    rule_count=rule_count,
                    对账轮次=round_no,
                    原回执编号=str(base_id or ""),
                    请求编号=request_key,
                    负责人=operator,
                    自动续办=bool(auto),
                    附注=(
                        f"按历史回执重算：{metrics['checked_rows']} 行，"
                        f"{rule_count}/{expected_count} 条规则原因"
                    ),
                    待补写原因=_reason_labels(assembled["missing"]),
                    已写入原因条数=str(written_count),
                    外来原因清单=_reason_labels(assembled["extras"]),
                    缺失原因=[
                        dict(reason) for reason in assembled["missing"]
                    ],
                    行数校验={
                        "balanced": metrics["balanced"],
                        "recheck": self._recheck_payload(report, metrics, complete, expected_count, rule_count),
                    },
                    完成时间=str(int(time.time())) if complete else "",
                )

        self._touch_report_receipt(report_id, receipt)
        return {
            "ok": True,
            "receipt": receipt,
            "confirmed": complete,
            "durable": True,
            "already": False,
            "message": (
                "复算完成，可确认统计"
                if complete
                else f"复算未齐：缺少 {len(assembled['missing'])} 条原因，不能确认统计"
            ),
        }

    def resume_recompute(self, request_id: str, *, operator: str = "值班员") -> dict[str, Any]:
        """恢复一份持久受理的复算，先办结再交回签收请求。"""
        for row in store.rows(self.MODULE):
            if (
                row.get("回执类型") == "复算"
                and str(row.get("请求编号")) == str(request_id)
                and row.get("status") != "已撤回"
            ):
                result = self.request_recompute(
                    row.get("报告编号"),
                    request_id=request_id,
                    operator=operator,
                    resume=True,
                )
                result["resumed"] = True
                return result
        return {"ok": False, "message": f"复算请求 {request_id} 不存在"}

    def _recheck_payload(
        self,
        report: dict[str, Any],
        metrics: dict[str, Any],
        complete: bool,
        expected_count: int,
        rule_count: int,
    ) -> dict[str, Any]:
        return {
            "报告校验行数": metrics["checked_rows"],
            "报告通过行数": metrics["passed_rows"],
            "报告失败行数": metrics["failed_rows"],
            "期望规则失败条数": expected_count,
            "回执规则失败条数": rule_count,
            "行数相符": metrics["balanced"],
            "原因齐备": bool(complete),
            "结论": self._conclusion(metrics),
        }

    @staticmethod
    def _conclusion(metrics: dict[str, Any]) -> str:
        if metrics["checked_rows"] and metrics["passed_rows"] == metrics["checked_rows"]:
            return f"{metrics['checked_rows']}行全部通过"
        if metrics["checked_rows"]:
            return (
                f"{metrics['checked_rows']}行中{metrics['passed_rows']}行通过、"
                f"{metrics['failed_rows']}行失败"
            )
        return "无实际校验行"

    def recheck(self, report_id: Any) -> dict[str, Any]:
        """按最新生效回执再次核对行数与原因是否齐备。"""
        report = self._report(report_id)
        if report is None:
            return {"ok": False, "found": False, "message": f"报告 {report_id} 不存在"}
        metrics = counting.row_metrics(report)
        receipt = self.latest_effective_receipt(report_id)
        if receipt is None:
            return {
                "ok": False,
                "found": True,
                "rows": metrics,
                "receipt": None,
                "message": "没有可用的对账回执",
            }
        receipt_metrics = {
            "checked_rows": counting.as_count(receipt.get("校验行数"), 0),
            "passed_rows": counting.as_count(receipt.get("通过行数"), 0),
            "failed_rows": counting.as_count(receipt.get("失败行数"), 0),
        }
        rows_match = all(
            receipt_metrics[key] == metrics[key]
            for key in ("checked_rows", "passed_rows", "failed_rows")
        ) and metrics["balanced"]
        reasons = _plain_reasons(receipt.get("原因明细", []))
        expected = self._expected_rule_count(report, reasons)
        rule_count = len(counting.merge_reasons(reasons))
        reasons_complete = (
            receipt.get("回执状态") == "已完成"
            and (expected == rule_count or receipt.get("回执类型") == "勘误")
        )
        return {
            "ok": True,
            "found": True,
            "report_id": report.get("id"),
            "receipt": receipt,
            "receipt_id": receipt.get("id"),
            "receipt_type": receipt.get("回执类型"),
            "rows": metrics,
            "receipt_rows": receipt_metrics,
            "rows_match": rows_match,
            "expected_rule_count": expected,
            "rule_failure_count": rule_count,
            "reasons_complete": reasons_complete,
            "consistent": rows_match and reasons_complete,
            "conclusion": self._conclusion(metrics),
        }

    # ------------------------------------------------------------ 原因勘误
    def _match_reason_keys(
        self, base_reasons: list[dict[str, Any]], selectors: Iterable[Any]
    ) -> tuple[list[str], list[str]]:
        """把 R7 / R7@2 / 原因键 等写法解析成基线里的原因键。"""
        keys = _reason_keys(base_reasons)
        matched: list[str] = []
        unmatched: list[str] = []
        for raw in selectors:
            text = str(raw or "").strip()
            if not text:
                continue
            if text in keys:
                matched.append(text)
                continue
            hit = [key for key in keys if key.split("@")[0].upper() == text.upper()]
            if not hit:
                hit = [
                    key for key in keys
                    if text.upper() in key.upper()
                ]
            if hit:
                matched.extend(hit)
            else:
                unmatched.append(text)
        return list(dict.fromkeys(matched)), unmatched

    def issue_correction(
        self,
        report_id: Any,
        *,
        duplicate_reasons: Iterable[Any] = (),
        basis: str | None = None,
        request_id: str | None = None,
        source_receipt_id: Any = None,
        operator: str = "复核员",
        rule: str | None = None,
    ) -> dict[str, Any]:
        """提交原因勘误，追加一份独立勘误回执。

        勘误只调整违规原因清单和失效依据；回执里的校验行数、通过行数、
        失败行数直接沿用原报告，绝不改动原报告或历史回执。
        """
        report = self._report(report_id)
        if report is None:
            return {"ok": False, "message": f"报告 {report_id} 不存在"}
        if source_receipt_id is not None:
            base = next(
                (row for row in store.rows(self.MODULE)
                 if str(row.get("id")) == str(source_receipt_id)),
                None,
            )
        else:
            base = self.latest_effective_receipt(report_id)
        if base is None:
            return {
                "ok": False,
                "message": "报告还没有对账回执，无法登记原因勘误",
            }
        if base.get("回执类型") == "勘误":
            # 再次勘误时，以当前有效原因 + 已失效原因为基线，避免把
            # 前一次勘误掉的原因重新带回清单。
            base_reasons = _plain_reasons(base.get("原因明细", [])) + _plain_reasons(
                base.get("无效原因明细", []))
        else:
            base_reasons = _plain_reasons(base.get("原因明细", []))

        selectors = list(duplicate_reasons)
        if rule:
            selectors.append(rule)
        invalid_keys, unmatched = self._match_reason_keys(base_reasons, selectors)
        if not invalid_keys:
            return {
                "ok": False,
                "message": "勘误原因不在当前回执的原因清单中",
                "unmatched": unmatched,
                "available": _reason_keys(base_reasons),
            }

        effective = [
            dict(reason, 状态="有效")
            for reason in base_reasons
            if str(reason.get("原因键")) not in invalid_keys
        ]
        invalid = [
            dict(reason, 状态="已勘误失效", 失效依据=basis or "重复采集")
            for reason in base_reasons
            if str(reason.get("原因键")) in invalid_keys
        ]
        metrics = counting.row_metrics(report)
        basis_text = str(basis or "重复采集")
        rule_count = len(counting.merge_reasons(effective))

        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            receipt = self._new_receipt(
                rows,
                report=report,
                kind="勘误",
                state="已完成",
                metrics=metrics,
                reasons=effective,
                rule_count=rule_count,
                原回执编号=str(base.get("id")),
                请求编号=str(request_id or ""),
                负责人=operator,
                失效依据=basis_text,
                附注=(
                    f"原因勘误：{('、'.join(invalid_keys))} 失效（{basis_text}）；"
                    f"行数不变，仍为 {metrics['checked_rows']} 行"
                ),
                无效原因清单=_reason_labels(invalid),
                无效原因明细=invalid,
                勘误原因=invalid_keys,
                行数不变=True,
                原报告行数={
                    "校验行数": str(metrics["checked_rows"]),
                    "通过行数": str(metrics["passed_rows"]),
                    "失败行数": str(metrics["failed_rows"]),
                },
                完成时间=str(int(time.time())),
            )
        self._touch_report_receipt(report_id, receipt)
        return {
            "ok": True,
            "receipt": receipt,
            "corrected": invalid_keys,
            "effective": _reason_keys(effective),
            "message": f"勘误回执 {receipt['id']} 已出具",
        }

    # ---------------------------------------------------------- 报告当前详情
    def report_detail(self, report_id: Any) -> dict[str, Any]:
        """当前报告详情：哪项被勘误、哪项仍有效，以及行数口径。"""
        report = self._report(report_id)
        if report is None:
            return {"found": False, "report_id": report_id}
        metrics = counting.row_metrics(report)
        receipts = self.receipts_for(report_id)
        effective = self.latest_effective_receipt(report_id)
        correction = self.latest_correction(report_id)
        historical = self.latest_receipt(report_id, kinds=["历史"])
        reasons = _plain_reasons(report.get("原因明细", []))
        if historical is not None and not reasons:
            reasons = _plain_reasons(historical.get("原因明细", []))
        if effective is not None:
            reasons = _plain_reasons(effective.get("原因明细", []))
        # 勘误可能发生在后续复算之前；只要报告上还有有效勘误，
        # 被勘误的原因就保持“已勘误失效”，不会被复算重新带回。
        invalid_keys: set[str] = set()
        basis = ""
        if correction is not None:
            invalid_keys = set(correction.get("勘误原因", []))
            basis = str(correction.get("失效依据", ""))
            known = {str(reason.get("原因键")) for reason in reasons}
            for reason in correction.get("无效原因明细", []):
                if str(reason.get("原因键")) not in known:
                    reasons.append(dict(reason))
        for reason in reasons:
            key = str(reason.get("原因键"))
            if key in invalid_keys:
                reason.update(状态="已勘误失效", 失效依据=basis or "重复采集")
            else:
                reason.setdefault("状态", "有效")
        rule_failure_count = len([
            reason for reason in reasons
            if reason.get("状态") != "已勘误失效"
        ])
        return {
            "found": True,
            "report": dict(report, **{
                "行数口径": {
                    "校验行数": metrics["checked_rows"],
                    "通过行数": metrics["passed_rows"],
                    "失败行数": metrics["failed_rows"],
                    "依据": "按实际校验行数",
                },
                "归因口径": {
                    "当前规则失败条数": counting.as_count(
                        effective.get("规则失败条数"), rule_failure_count
                    ) if effective is not None else rule_failure_count,
                    "当前有效原因条数": rule_failure_count,
                    "历史规则失败条数": counting.as_count(
                        historical.get("规则失败条数"), rule_failure_count
                    ) if historical is not None else None,
                    "有效原因": _reason_labels(
                        [reason for reason in reasons if reason.get("状态") != "已勘误失效"]
                    ),
                    "失效原因": _reason_labels(
                        [reason for reason in reasons if reason.get("状态") == "已勘误失效"]
                    ),
                    "依据": "按规则原因条数，一行可有多条原因",
                },
                "当前回执编号": effective.get("id") if effective else None,
                "历史回执编号": historical.get("id") if historical else None,
                "最新勘误回执编号": correction.get("id") if correction else None,
            }),
            "report_rows": metrics,
            "reasons": reasons,
            "invalidated_reasons": [
                reason for reason in reasons if reason.get("状态") == "已勘误失效"
            ],
            "effective_reasons": [
                reason for reason in reasons if reason.get("状态") != "已勘误失效"
            ],
            "receipts": receipts,
            "current_receipt": effective,
            "historical_receipt": historical,
            "latest_correction": correction,
        }

    # ------------------------------------------------------------- 签收解析
    def resolve_for_signoff(
        self,
        report_id: Any,
        *,
        request_id: str | None = None,
        receipt_id: Any = None,
        operator: str = "值班员",
        auto: bool = False,
    ) -> dict[str, Any]:
        """质量签收入口解析可用回执。

        * 持历史回执可直接签收（历史回执的原因已固定）；
        * 持有未办结的复算则先恢复执行，办结后再交回签收；
        * 上次只得到“未齐”提示时，允许签收入口自己执行最后的复算；
        * 仍然未齐则拒绝确认统计。
        """
        report = self._report(report_id)
        if report is None:
            return {"ok": False, "message": f"报告 {report_id} 不存在"}

        receipt = None
        if receipt_id is not None:
            receipt = next(
                (row for row in store.rows(self.MODULE)
                 if str(row.get("id")) == str(receipt_id)),
                None,
            )
            if receipt is None:
                return {"ok": False, "message": f"回执 {receipt_id} 不存在"}

        if receipt is not None and receipt.get("回执状态") == "已完成":
            return {"ok": True, "receipt": receipt, "resumed": False}

        if receipt is not None and receipt.get("回执状态") in ("未齐", "受理"):
            request_key = str(receipt.get("请求编号") or request_id or "")
            result = self.request_recompute(
                report_id,
                request_id=request_key or None,
                operator=operator,
                auto=auto,
                resume=True,
                resume_receipt_id=receipt.get("id"),
            )
            if not result.get("confirmed"):
                return {
                    "ok": False,
                    "message": result.get("message", "复算未齐，不能确认统计"),
                    "receipt": result.get("receipt"),
                    "missing": (result.get("receipt") or {}).get("待补写原因"),
                }
            current = result["receipt"]
            return {
                "ok": True,
                "receipt": current,
                "resumed": True,
                "same_request": bool(request_key),
            }

        if receipt is not None and receipt.get("status") == "已撤回":
            return {"ok": False, "message": "回执已撤回，不能确认统计"}

        # 没有指定回执时，先找同一签收请求持久受理的复算。
        request_key = str(request_id or "").strip()
        durable = None
        if request_key:
            durable = next(
                (row for row in store.rows(self.MODULE)
                 if row.get("回执类型") == "复算"
                 and str(row.get("报告编号")) == str(report_id)
                 and str(row.get("请求编号")) == request_key
                 and row.get("status") != "已撤回"),
                None,
            )
            if durable is not None and durable.get("回执状态") == "已完成":
                return {"ok": True, "receipt": durable, "resumed": False}
        # 上次只收到“未齐”提示时，也允许签收入口自己执行最后的复算：
        # 找该报告最近一份尚未办结的复算，恢复它而不是另开一轮。
        if durable is None:
            durable = next(
                (row for row in sorted(
                    store.rows(self.MODULE),
                    key=lambda item: int(item.get("id", 0)),
                    reverse=True)
                 if row.get("回执类型") == "复算"
                 and str(row.get("报告编号")) == str(report_id)
                 and row.get("回执状态") != "已完成"
                 and row.get("status") != "已撤回"),
                None,
            )
        if durable is not None:
            result = self.request_recompute(
                report_id,
                request_id=durable.get("请求编号") or request_key or None,
                operator=operator,
                auto=auto,
                resume=True,
            )
            if not result.get("confirmed"):
                return {
                    "ok": False,
                    "message": result.get("message", "复算未齐，不能确认统计"),
                    "receipt": result.get("receipt"),
                    "missing": (result.get("receipt") or {}).get("待补写原因"),
                }
            return {
                "ok": True,
                "receipt": result["receipt"],
                "resumed": True,
                "same_request": bool(
                    request_key
                    and str(durable.get("请求编号")) == request_key),
            }

        # 已经办结的复算就是最近的复算口径，直接沿用，不重开一轮。
        completed_recompute = self.latest_completed_receipt(
            report_id, kinds=["复算"])
        if completed_recompute is not None:
            correction = self.latest_correction(report_id)
            if correction is None or int(correction.get("id", 0)) < int(
                    completed_recompute.get("id", 0)):
                return {
                    "ok": True,
                    "receipt": completed_recompute,
                    "resumed": False,
                }

        latest = self.latest_effective_receipt(report_id)
        if latest is not None and latest.get("回执状态") == "已完成":
            return {"ok": True, "receipt": latest, "resumed": False}

        # 没有可用回执：由质量入口自己执行最后一次复算。
        result = self.request_recompute(
            report_id,
            request_id=request_key or None,
            operator=operator,
            auto=auto,
            resume=False,
        )
        if result.get("confirmed"):
            return {"ok": True, "receipt": result.get("receipt"), "resumed": True}
        return {
            "ok": False,
            "message": result.get("message", "复算未齐，不能确认统计"),
            "receipt": result.get("receipt"),
            "missing": (result.get("receipt") or {}).get("待补写原因"),
        }
