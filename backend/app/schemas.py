"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    action: str
    remark: str | None = None


class RecomputePayload(BaseModel):
    """质量复算请求：request_id 用于持久受理与幂等续办。"""

    request_id: str | None = None
    operator: str = "值班员"
    resume: bool = False
    auto: bool = False


class CorrectionPayload(BaseModel):
    """原因勘误请求：只调整违规原因清单，不改变校验行数。"""

    reasons: list[str] = Field(default_factory=list)
    reason: str | None = None
    basis: str | None = None
    request_id: str | None = None
    source_receipt_id: int | None = None
    operator: str = "复核员"


class SignoffPayload(BaseModel):
    """质量签收请求：同一 request_id 只落一笔有效签收。"""

    receipt_id: int | None = None
    request_id: str | None = None
    operator: str = "值班员"
    auto: bool = False
    remark: str | None = None
