"""个人成果的持久化与用户可见性查询。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.workspace.models import Deliverable
from yuxi.shared.datetime import utc_now


class DeliverableRepository:
    """以用户和 APP 为边界读取已发布成果。"""

    def __init__(self, db: AsyncSession):
        """绑定调用方拥有事务的数据库会话。"""
        self.db = db

    async def get_for_user(self, deliverable_id: str, uid: str, *, app_id: str | None = None) -> Deliverable | None:
        """读取指定身份可见的成果，其他身份统一返回不存在。"""
        return await self.db.scalar(
            select(Deliverable).where(
                Deliverable.id == deliverable_id, Deliverable.uid == uid, Deliverable.app_id == app_id, Deliverable.deleted_at.is_(None)
            )
        )

    async def get_publication(self, run_id: str, operation_id: str, source_path: str) -> Deliverable | None:
        """按发布来源键读取同一工具调用已经保存的副本。"""
        return await self.db.scalar(
            select(Deliverable).where(
                Deliverable.run_id == run_id,
                Deliverable.operation_id == operation_id,
                Deliverable.source_path == source_path,
            )
        )

    async def for_web_result(self, *, uid: str, thread_id: str, turn_id: str, run_id: str) -> list[Deliverable]:
        """读取指定 Web 结果 Run 已发布且可读取的当前用户成果。"""
        rows = await self.db.scalars(
            select(Deliverable)
            .where(
                Deliverable.uid == uid,
                Deliverable.app_id.is_(None),
                Deliverable.thread_id == thread_id,
                Deliverable.turn_id == turn_id,
                Deliverable.run_id == run_id,
                Deliverable.deleted_at.is_(None),
                Deliverable.saved_path.is_not(None),
            )
            .order_by(Deliverable.created_at, Deliverable.id)
        )
        return list(rows)

    async def add(self, deliverable: Deliverable) -> Deliverable:
        """在当前事务登记已经落盘的成果，不自行提交。"""
        self.db.add(deliverable)
        await self.db.flush()
        return deliverable

    async def list_for_user(
        self, *, uid: str, query: str, file_type: str, page: int, page_size: int, app_id: str | None = None
    ) -> tuple[list[tuple[Deliverable, str | None]], int]:
        """按文件名与类型分页查询当前用户成果及来源对话标题。"""
        predicates = [
            Deliverable.uid == uid,
            Deliverable.app_id == app_id,
            Deliverable.archive_id.is_(None),
            Deliverable.deleted_at.is_(None),
        ]
        if query:
            predicates.append(Deliverable.name.icontains(query, autoescape=True))
        categories = {
            "image": Deliverable.mime_type.startswith("image/"),
            "video": Deliverable.mime_type.startswith("video/"),
            "audio": Deliverable.mime_type.startswith("audio/"),
            "document": or_(
                Deliverable.mime_type.startswith("text/"),
                Deliverable.mime_type.in_(
                    [
                        "application/pdf",
                        "application/msword",
                        "application/vnd.ms-excel",
                        "application/vnd.ms-powerpoint",
                        "application/rtf",
                    ]
                ),
                Deliverable.mime_type.startswith("application/vnd.openxmlformats-officedocument."),
                Deliverable.mime_type.startswith("application/vnd.oasis.opendocument."),
            ),
        }
        if file_type == "other":
            predicates.append(not_(or_(*categories.values())))
        elif file_type != "all":
            predicates.append(categories[file_type])
        total = await self.db.scalar(select(func.count()).select_from(Deliverable).where(*predicates))
        rows = await self.db.execute(
            select(Deliverable, Session.title)
            .outerjoin(
                Session,
                and_(Session.thread_id == Deliverable.thread_id, Session.uid == uid, Session.app_id == app_id),
            )
            .where(*predicates)
            .order_by(Deliverable.created_at.desc(), Deliverable.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(rows.all()), int(total or 0)

    # 用成果 ID 和用户 UID 归档 Web 成果，返回本轮归档标识。
    async def archive_for_user(self, deliverable_id: str, uid: str, archive_id: UUID) -> UUID | None:
        """原子归档并复用已经存在的归档标识。"""
        return await self.db.scalar(
            update(Deliverable)
            .where(Deliverable.id == deliverable_id, Deliverable.uid == uid, Deliverable.app_id.is_(None), Deliverable.deleted_at.is_(None))
            .values(
                archive_id=func.coalesce(Deliverable.archive_id, archive_id), archived_at=func.coalesce(Deliverable.archived_at, utc_now())
            )
            .returning(Deliverable.archive_id)
        )

    # 按成果 ID、用户 UID 和归档标识撤销，返回目标是否仍与这次归档相符。
    async def undo_archive_for_user(self, deliverable_id: str, uid: str, archive_id: UUID) -> bool:
        """旧提示无法撤销更新的归档，已撤销时允许重试。"""
        restored_id = await self.db.scalar(
            update(Deliverable)
            .where(
                Deliverable.id == deliverable_id,
                Deliverable.uid == uid,
                Deliverable.app_id.is_(None),
                Deliverable.deleted_at.is_(None),
                or_(Deliverable.archive_id == archive_id, Deliverable.archive_id.is_(None)),
            )
            .values(archive_id=None, archived_at=None)
            .returning(Deliverable.id)
        )
        return restored_id is not None

    async def change_archive_for_user(self, *, deliverable_id: str, uid: str, archived_at: datetime, delete: bool) -> bool:
        """更改匹配归档版本的成果记录，删除后交给 Worker 回收副本。"""
        values = {"deleted_at": utc_now()} if delete else {"archive_id": None, "archived_at": None}
        return (
            await self.db.scalar(
                update(Deliverable)
                .where(
                    Deliverable.id == deliverable_id,
                    Deliverable.uid == uid,
                    Deliverable.app_id.is_(None),
                    Deliverable.deleted_at.is_(None),
                    Deliverable.archived_at == archived_at,
                )
                .values(**values)
                .returning(Deliverable.id)
            )
            is not None
        )

    async def lock_deleted_snapshots(self, *, limit: int) -> list[Deliverable]:
        """锁定待回收的副本，允许其他 Worker 处理不同记录。"""
        rows = await self.db.scalars(
            select(Deliverable)
            .where(Deliverable.deleted_at.is_not(None), Deliverable.saved_path.is_not(None))
            .order_by(Deliverable.deleted_at, Deliverable.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(rows)
