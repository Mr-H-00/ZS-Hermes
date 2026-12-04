"""个人归档的读取、批量操作与清理用例。"""

from datetime import datetime, timedelta
from typing import Literal, NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.thread_archives import change_archived_thread
from yuxi.modules.archives.repository import ArchiveRepository
from yuxi.modules.schedules.service import change_archived_schedule
from yuxi.modules.workspace.repositories.deliverables import DeliverableRepository
from yuxi.shared.datetime import format_utc_datetime
from yuxi.shared.errors import ResourceNotFoundError, StateConflictError

ArchiveKind = Literal["thread", "schedule", "deliverable"]
ArchiveOperation = Literal["restore", "delete"]
MAX_RETENTION_DAYS = 36_500


class ArchiveTarget(NamedTuple):
    """归档版本用于防止旧页面操作另一轮归档。"""

    kind: ArchiveKind
    id: str
    archived_at: datetime


async def list_archives(db: AsyncSession, *, uid: str, kind: str, project_id: str | None, query: str) -> dict:
    """返回筛选后的条目与该用户可选的项目。"""
    repo = ArchiveRepository(db)
    rows = await repo.list_for_user(uid, kind=kind, project_id=project_id, query=query.strip())
    projects = await repo.list_projects_for_user(uid)
    return {
        "items": [
            {
                "kind": row.kind,
                "id": row.id,
                "title": row.title,
                "project_id": row.project_id,
                "project_name": row.project_name,
                "project_deleted": row.project_status == "deleted",
                "created_at": format_utc_datetime(row.created_at),
                "archived_at": format_utc_datetime(row.archived_at),
            }
            for row in rows
        ],
        "projects": [{"id": row.id, "name": row.name, "deleted": row.status == "deleted"} for row in projects],
    }


async def get_retention(db: AsyncSession, uid: str) -> dict:
    """返回当前账号的清理周期，空值表示永久保留。"""
    return {"days": await ArchiveRepository(db).get_retention_days(uid)}


async def save_retention(db: AsyncSession, uid: str, days: int | None) -> dict:
    """提交当前账号选择的清理周期并返回保存值。"""
    await ArchiveRepository(db).set_retention_days(uid, days)
    await db.commit()
    return {"days": days}


async def change_archives(db: AsyncSession, *, uid: str, operation: ArchiveOperation, targets: list[ArchiveTarget]) -> dict:
    """按条目提交与回报，部分冲突时仍处理其余归档。"""
    changed = 0
    failures = []
    for target in dict.fromkeys(targets):
        try:
            await _change_entry(db, uid, target, delete=operation == "delete")
            await db.commit()
            changed += 1
        except (ResourceNotFoundError, StateConflictError) as error:
            await db.rollback()
            failures.append({"kind": target.kind, "id": target.id, "message": str(error)})
    return {"changed": changed, "failures": failures}


async def delete_expired_archives(db: AsyncSession, now: datetime) -> int:
    """用手动删除的状态转换清理到期条目，并在每次删除前复核周期。"""
    repo = ArchiveRepository(db)
    deleted = 0
    candidates = await repo.list_expired(now)
    for row in candidates:
        days = await repo.get_retention_days(row.uid, lock=True)
        cutoff = now - timedelta(days=days) if days is not None else None
        if cutoff is None or row.archived_at > cutoff:
            await db.rollback()
            continue
        try:
            await _change_entry(db, row.uid, ArchiveTarget(row.kind, row.id, row.archived_at), delete=True, cutoff=cutoff)
            await db.commit()
            deleted += 1
        except (ResourceNotFoundError, StateConflictError):
            # 另一请求可能已移除条目，未完成的协作工作留待后续清理。
            await db.rollback()
    return deleted


# 通过资源所属领域执行状态变更，调用方负责提交。
async def _change_entry(db: AsyncSession, uid: str, target: ArchiveTarget, *, delete: bool, cutoff: datetime | None = None) -> None:
    """仅修改属于当前 Web 用户的指定归档版本。"""
    if target.kind == "thread":
        await change_archived_thread(
            db=db, scope=ActorScope(uid=uid, app_id=None), thread_id=target.id, archived_at=target.archived_at, delete=delete, cutoff=cutoff
        )
    elif target.kind == "schedule":
        await change_archived_schedule(db=db, uid=uid, job_id=target.id, archived_at=target.archived_at, delete=delete)
    else:
        changed = await DeliverableRepository(db).change_archive_for_user(
            deliverable_id=target.id, uid=uid, archived_at=target.archived_at, delete=delete
        )
        if not changed:
            raise ResourceNotFoundError("成果归档不存在或已变更")
