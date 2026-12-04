"""定期删除用户选择清理的归档及已删除成果的副本。"""

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.archives.service import delete_expired_archives
from yuxi.modules.workspace.services.deliverables import purge_deleted_deliverable_snapshots
from yuxi.shared.datetime import utc_now


async def cleanup_archives(_context: dict) -> None:
    """按归档时间执行到期删除，回收已提交删除的成果副本。"""
    async with pg_manager.get_async_session_context() as db:
        await delete_expired_archives(db, utc_now())
        await purge_deleted_deliverable_snapshots(db)
