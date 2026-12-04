"""已归档 Thread 的恢复与删除。"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.workspace.repositories.projects import ProjectRepository
from yuxi.shared.errors import ResourceNotFoundError, StateConflictError


# 在用户和 APP 范围内修改指定归档版本，事务由调用方提交。
async def change_archived_thread(
    *, db: AsyncSession, scope: ActorScope, thread_id: str, archived_at: datetime, delete: bool, cutoff: datetime | None = None
) -> None:
    """恢复指定会话，或在安全边界内删除其协作分支。"""
    repo = SessionRepository(db)
    target = await repo.get_session_by_thread_id(thread_id)
    if target is None or target.uid != scope.uid or target.app_id != scope.app_id:
        raise ResourceNotFoundError("对话归档不存在")
    project = await ProjectRepository(db).lock_for_user(target.project_id, scope.uid)
    members = await repo.lock_tree_sessions(tree_root_thread_id=target.tree_root_thread_id, uid=scope.uid, app_id=scope.app_id)
    if delete and target.status == "deleted" and target.archived_at == archived_at:
        return
    if target.status != "archived" or target.archived_at != archived_at:
        raise ResourceNotFoundError("对话归档不存在或已变更")
    if not delete:
        if project is None or project.status != "active":
            raise StateConflictError("原项目已删除，无法取消归档")
        target.status = "active"
        target.archived_at = None
        return

    descendants = [
        row for row in members if row.thread_id == target.thread_id or row.cooperation_path.startswith(f"{target.cooperation_path}/")
    ]
    if cutoff is not None and any(row.status == "archived" and row.archived_at and row.archived_at > cutoff for row in descendants):
        raise StateConflictError("分支内仍有未到期的协作归档")
    if await repo.has_unfinished_work(thread_ids=[row.thread_id for row in descendants], uid=scope.uid, app_id=scope.app_id):
        raise StateConflictError("协作分支仍有未完成的工作，暂时无法删除")
    for row in descendants:
        row.status = "deleted"
