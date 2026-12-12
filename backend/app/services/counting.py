"""行数与归因计数的共用口径。

校验报告、异常明细和质量复算都从这里读取同一份输入：
* 报告只负责“行数”（校验行数、通过行、失败行）；
* 异常明细负责“原因条数”（一条失败行可以同时违反多条规则）；
* 两者由统计对账回执放在一起，保证分母永远按行计算，原因永远按条计数。

本模块只做纯计算，不读写数据库，方便三个入口复用同一套解释。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# 管道异常原因的历史文本格式：规则[R4]校验失败: range
_RULE_IN_TEXT = re.compile(r"规则\s*\[([^\]]+)\]")
# 规则名称里常见的编号形式，例如 R4、R7。
_RULE_TOKEN = re.compile(r"R\d+", re.IGNORECASE)

_REASON_FIELD_NAMES = ("规则", "规则名称", "规则编号", "rule", "rule_name", "rule_id")
_ROW_FIELD_NAMES = ("行号", "row", "row_index", "row_no")


def as_count(value: Any, default: int | None = None) -> int | None:
    """把报告字段里的计数转成整数。

    历史报告可能把展示文案直接写在计数字段里。这里保持原行为：
    非数字不猜测，返回 ``default``（汇总时视为没有可计算的行数）。
    不把 ``True`` / ``False`` 当作 1 / 0，避免布尔值悄悄进入分母。
    同时兼容 ``2.0`` 这类由数值序列化得到的字符串。
    """
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else default
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    if text.endswith(".0") and text[:-2].isdigit():
        return int(text[:-2])
    return default


def normalize_rule(raw: Any, fallback_text: str = "") -> str:
    """提取规则归因标识。

    优先使用规则自身的名称/编号；若只有异常原因文本，则识别
    ``规则[R4]`` 或独立的 ``R7``。无法识别时保留原文，绝不把
    空字符串当作一条规则原因。
    """
    candidate = str(raw or "").strip()
    if candidate:
        match = _RULE_IN_TEXT.search(candidate)
        if match:
            return match.group(1).strip()
        return candidate
    text = str(fallback_text or "")
    match = _RULE_IN_TEXT.search(text)
    if match:
        return match.group(1).strip()
    match = _RULE_TOKEN.search(text)
    if match:
        return match.group(0).upper()
    return "未标注"


def normalize_row(raw: Any) -> str:
    """统一行号展示；空行号不等于“没有问题”，仍会形成独立原因键。"""
    if raw is None:
        return ""
    text = str(raw).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def reason_key(rule: str, row: str) -> str:
    """一条失败原因的身份：规则 + 行号。

    同一行同时违反 R4、R7 会得到 ``R4@2``、``R7@2`` 两个原因键，
    但它们仍只属于一个失败行。
    """
    return f"{rule}@{row}" if row else rule


def reason_from_pipeline_issue(
    result: dict[str, Any], issue: dict[str, Any]
) -> dict[str, Any]:
    """把规则执行结果中的一条 issue 转成统一原因记录。"""
    rule_name = issue.get("rule_name") or issue.get("规则名称")
    rule = normalize_rule(
        rule_name or issue.get("rule") or issue.get("rule_id"),
        str(issue.get("check_type") or ""),
    )
    row = normalize_row(result.get("row_index"))
    return {
        "原因键": reason_key(rule, row),
        "规则": rule,
        "规则名称": rule_name or rule,
        "行号": row,
        "字段": str(issue.get("field") or ""),
        "校验类型": str(issue.get("check_type") or ""),
        "来源": "pipeline",
        "状态": "有效",
        "已写入": False,
    }


def reason_from_anomaly(anomaly: dict[str, Any]) -> dict[str, Any]:
    """把一条异常明细转成统一原因记录。

    兼容显式规则字段和只写了“规则[R4]...”的历史文本。
    """
    explicit_rule = next(
        (anomaly.get(name) for name in _REASON_FIELD_NAMES
         if str(anomaly.get(name) or "").strip()),
        None,
    )
    explicit_row = next(
        (anomaly.get(name) for name in _ROW_FIELD_NAMES
         if str(anomaly.get(name) or "").strip()),
        None,
    )
    text = str(anomaly.get("异常原因") or anomaly.get("reason") or "")
    rule = normalize_rule(explicit_rule, text)
    row = normalize_row(explicit_row)
    return {
        "原因键": reason_key(rule, row),
        "规则": rule,
        "规则名称": str(explicit_rule or rule),
        "行号": row,
        "字段": str(anomaly.get("字段名") or anomaly.get("field") or ""),
        "异常编号": str(anomaly.get("登记编号") or anomaly.get("id") or ""),
        "异常记录编号": anomaly.get("id"),
        "来源": "anomaly",
        "状态": "有效",
        "已写入": True,
    }


def merge_reasons(reasons: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按原因键去重，重复采集的同一原因是同一个归因，不重复计数。"""
    merged: dict[str, dict[str, Any]] = {}
    for reason in reasons:
        key = str(reason.get("原因键") or reason_key(
            str(reason.get("规则") or "未标注"),
            normalize_row(reason.get("行号")),
        ))
        current = merged.get(key)
        if current is None:
            merged[key] = dict(reason, 原因键=key)
            continue
        # 两条记录指向同一原因时保留更完整的一条；不增加原因条数。
        if reason.get("已写入") and not current.get("已写入"):
            current["已写入"] = True
        if reason.get("异常记录编号") and not current.get("异常记录编号"):
            current["异常记录编号"] = reason["异常记录编号"]
        if reason.get("字段") and not current.get("字段"):
            current["字段"] = reason["字段"]
        current.setdefault("重复记录数", 0)
        current["重复记录数"] += 1
    return list(merged.values())


def row_metrics(report: dict[str, Any]) -> dict[str, Any]:
    """从报告字段读取行数口径。

    通过率和异常率的分母固定为 ``校验行数``（实际校验行数），
    不会因为一行违反多条规则而变大。
    """
    checked = as_count(report.get("校验行数"), 0) or 0
    passed = as_count(report.get("通过行数"), 0) or 0
    stored_failed = as_count(report.get("异常行数"))
    if stored_failed is None:
        stored_failed = max(checked - passed, 0)
    balanced = checked == passed + stored_failed
    return {
        "checked_rows": checked,
        "passed_rows": passed,
        "failed_rows": stored_failed,
        "balanced": balanced,
    }


def summarize_rule_results(rule_results: list[dict[str, Any]]) -> dict[str, Any]:
    """报告与异常明细共用的输入处理。

    ``rule_results`` 是逐行结果。行数由结果列表长度和 ``passed`` 决定；
    原因条数由失败行里的 issue 数决定。一行失败并违反 R4、R7 时：
    checked_rows=2, passed_rows=1, failed_rows=1, rule_failure_count=2。
    """
    checked = len(rule_results)
    passed = sum(1 for result in rule_results if result.get("passed"))
    failed_rows = checked - passed
    reasons = [
        reason_from_pipeline_issue(result, issue)
        for result in rule_results
        if not result.get("passed")
        for issue in result.get("issues", [])
    ]
    merged = merge_reasons(reasons)
    return {
        "checked_rows": checked,
        "passed_rows": passed,
        "failed_rows": failed_rows,
        "reasons": merged,
        "rule_failure_count": len(merged),
        "anomaly_record_count": len(reasons),
    }


def rates(checked: int, passed: int, failed: int) -> tuple[float, float]:
    """报告、复算和汇总共用同一个通过率公式。"""
    if checked <= 0:
        return 0, 0
    return round(passed / checked * 100, 2), round(failed / checked * 100, 2)
