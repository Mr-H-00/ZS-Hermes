"""个人归档管理的 Web 接口。"""

from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.api.dependencies.auth import get_db, get_required_web_user
from yuxi.modules.archives.service import (
    MAX_RETENTION_DAYS,
    ArchiveKind,
    ArchiveOperation,
    ArchiveTarget,
    change_archives,
    get_retention,
    list_archives,
    save_retention,
)
from yuxi.modules.identity.models import User

archives = APIRouter(prefix="/archives", tags=["archives"])


class ArchiveSelection(BaseModel):
    """客户所见的条目类型、身份与归档版本。"""

    kind: ArchiveKind
    id: str = Field(min_length=1, max_length=64)
    archived_at: AwareDatetime


class ArchiveChange(BaseModel):
    """单条与批量归档操作共用相同的请求。"""

    operation: ArchiveOperation
    targets: list[ArchiveSelection] = Field(min_length=1, max_length=100)


class RetentionChange(BaseModel):
    """空值表示永久保留，其余为完整天数。"""

    days: int | None = Field(ge=1, le=MAX_RETENTION_DAYS, strict=True)


@archives.get("")
async def get_archives(
    kind: Literal["all", "thread", "schedule", "deliverable"] = "all",
    project_id: str | None = Query(None, max_length=64),
    query: str = Query("", max_length=255),
    user: User = Depends(get_required_web_user),
    db: AsyncSession = Depends(get_db),
):
    """按项目、类型与标题检索当前用户的归档。"""
    return await list_archives(db, uid=str(user.uid), kind=kind, project_id=project_id, query=query)


@archives.post("/actions")
async def apply_archive_action(body: ArchiveChange, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)):
    """应用恢复或删除，返回已提交的数量和冲突条目。"""
    targets = [ArchiveTarget(item.kind, item.id, item.archived_at) for item in body.targets]
    return await change_archives(db, uid=str(user.uid), operation=body.operation, targets=targets)


@archives.get("/retention")
async def get_archive_retention(user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)):
    """读取当前账号的归档清理配置。"""
    return await get_retention(db, str(user.uid))


@archives.put("/retention")
async def update_archive_retention(body: RetentionChange, user: User = Depends(get_required_web_user), db: AsyncSession = Depends(get_db)):
    """提交当前账号的归档清理配置。"""
    return await save_retention(db, str(user.uid), body.days)
