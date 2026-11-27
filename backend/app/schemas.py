"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field


class ActionPayload(BaseModel):
    # 允许动作携带实物片段所需的扩展字段（批次/片号/校验值/内容等）。
    model_config = ConfigDict(extra="allow")

    action: str
    remark: str | None = None
    batch: str | None = None
    seq: str | int | None = None
    checksum: str | None = None
    content: str | None = None
    content_base64: str | None = None
    empty: bool | None = None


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
