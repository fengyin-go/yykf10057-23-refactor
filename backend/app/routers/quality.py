"""质量对账端点：统计对账回执、质量复算、原因勘误、重新核对与质量签收。

这些路径必须注册在 ``/api/{module}`` 资源路由之前，否则 ``reports``、
``quality`` 这类固定路径会被动态路径抢先匹配。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.schemas import (
    ActionResult,
    CorrectionPayload,
    RecomputePayload,
    SignoffPayload,
)
from app.services import service_for

router = APIRouter(prefix="/api/quality", tags=["质量对账"])


def _signoff_response(result: dict[str, Any]) -> ActionResult:
    ok = bool(result.get("ok"))
    message = result.get("message") or (
        "质量签收已发布" if ok else "质量签收未发布"
    )
    entry = {
        key: value
        for key, value in result.items()
        if key not in ("message",)
    }
    return ActionResult(ok=ok, message=message, entry=entry)


@router.get("/reports/{report_id}/reconciliation")
def report_reconciliation(report_id: int) -> ActionResult:
    """读取报告的当前对账详情：行数口径、原因清单、勘误状态与回执历史。"""
    svc = service_for("reconciliation")
    detail = svc.report_detail(report_id)
    if not detail.get("found"):
        raise HTTPException(status_code=404, detail=f"校验报告 {report_id} 不存在")
    return ActionResult(ok=True, message="报告对账详情", entry=detail)


@router.get("/reports/{report_id}/receipts")
def report_receipts(report_id: int) -> ActionResult:
    """列出报告的全部对账回执（历史、复算、勘误各自独立保留）。"""
    svc = service_for("reconciliation")
    report = service_for("report").get_entry(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"校验报告 {report_id} 不存在")
    receipts = svc.receipts_for(report_id)
    return ActionResult(
        ok=True,
        message=f"共 {len(receipts)} 份回执",
        entry={"report_id": report_id, "receipts": receipts},
    )


@router.get("/receipts/{receipt_id}")
def get_receipt(receipt_id: int) -> ActionResult:
    """查询单份统计对账回执。"""
    svc = service_for("reconciliation")
    receipt = svc.get_entry(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"对账回执 {receipt_id} 不存在")
    quality = service_for("quality").compute_receipt_quality(receipt)
    return ActionResult(
        ok=True, message="回执详情", entry={"receipt": receipt, "quality": quality})


@router.post("/reports/{report_id}/recompute")
def recompute_report(report_id: int, payload: RecomputePayload) -> ActionResult:
    """受理质量复算。

    * 只按统计对账回执重算，另一次实际复验产生的新失败不进入旧报告；
    * 原因未齐时回执为“未齐”，不能确认统计；
    * 相同 request_id 再次提交返回原回执；``resume=true`` 时继续办结。
    """
    svc = service_for("reconciliation")
    result = svc.request_recompute(
        report_id,
        request_id=payload.request_id,
        operator=payload.operator,
        auto=payload.auto,
        resume=payload.resume,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return ActionResult(
        ok=bool(result.get("confirmed")),
        message=result.get("message", "复算完成"),
        entry={key: value for key, value in result.items() if key != "message"},
    )


@router.post("/recompute-requests/{request_id}/resume")
def resume_recompute(request_id: str, operator: str = Query(default="值班员")) -> ActionResult:
    """恢复一份持久受理的复算，先办结再交回签收请求。"""
    svc = service_for("reconciliation")
    result = svc.resume_recompute(request_id, operator=operator)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return ActionResult(
        ok=bool(result.get("confirmed")),
        message=result.get("message", "复算已恢复"),
        entry={key: value for key, value in result.items() if key != "message"},
    )


@router.post("/reports/{report_id}/corrections")
def correct_reasons(report_id: int, payload: CorrectionPayload) -> ActionResult:
    """提交原因勘误，出具独立对账记录；不改变原报告的校验行数。"""
    svc = service_for("reconciliation")
    selectors: list[Any] = list(payload.reasons or [])
    if payload.reason:
        selectors.append(payload.reason)
    if not selectors:
        return ActionResult(ok=False, message="请提供需要勘误的原因（如 R7）")
    result = svc.issue_correction(
        report_id,
        duplicate_reasons=selectors,
        basis=payload.basis,
        request_id=payload.request_id,
        source_receipt_id=payload.source_receipt_id,
        operator=payload.operator,
    )
    if not result.get("ok") and "不存在" in str(result.get("message")):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return ActionResult(
        ok=bool(result.get("ok")),
        message=result.get("message", "勘误已登记"),
        entry={key: value for key, value in result.items() if key != "message"},
    )


@router.post("/reports/{report_id}/recheck")
def recheck_report(report_id: int) -> ActionResult:
    """按最新生效回执重新核对行数与规则失败条数。"""
    svc = service_for("reconciliation")
    result = svc.recheck(report_id)
    if not result.get("found"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return ActionResult(
        ok=bool(result.get("ok")),
        message=result.get("conclusion") or result.get("message", "核对完成"),
        entry=result,
    )


@router.post("/reports/{report_id}/signoff")
def sign_report(report_id: int, payload: SignoffPayload) -> ActionResult:
    """按对账回执办理质量签收。

    * 持原回执可直接办理一次签名；
    * 已有持久受理的复算时先恢复执行，办结后交回同一签收请求；
    * 上次只收到未齐提示时，允许签收入口自己执行最后一次复算；
    * 同一请求（自动续办与人工办理相遇）只发布一笔有效签收。
    """
    reconciliation_svc = service_for("reconciliation")
    signoff_svc = service_for("signoff")

    resolved = reconciliation_svc.resolve_for_signoff(
        report_id,
        request_id=payload.request_id,
        receipt_id=payload.receipt_id,
        operator=payload.operator,
        auto=payload.auto,
    )
    if not resolved.get("ok"):
        return ActionResult(
            ok=False,
            message=resolved.get("message", "没有可用回执，不能签收"),
            entry={"receipt": resolved.get("receipt"), "missing": resolved.get("missing")},
        )

    result = signoff_svc.issue(
        report_id=report_id,
        receipt=resolved["receipt"],
        request_id=payload.request_id,
        operator=payload.operator,
        auto=payload.auto,
        remark=payload.remark or "",
    )
    result["resumed"] = resolved.get("resumed", False)
    return _signoff_response(result)


@router.get("/reports/{report_id}/signoffs")
def list_signoffs(report_id: int) -> ActionResult:
    """列出某报告的有效质量签收，用于确认没有重复发布。"""
    signoffs = service_for("signoff").valid_signoffs(report_id)
    return ActionResult(
        ok=True,
        message=f"共 {len(signoffs)} 笔有效签收",
        entry={"report_id": report_id, "signoffs": signoffs, "count": len(signoffs)},
    )
