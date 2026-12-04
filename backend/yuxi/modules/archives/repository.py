"""从三个领域投影个人归档，并保存账号的清理周期。"""

from datetime import datetime

from sqlalchemy import DateTime, and_, func, literal, select, text, union_all
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.identity.models import User, UserConfig
from yuxi.modules.schedules.models import ScheduledAgentJob
from yuxi.modules.workspace.models import Deliverable, Project
from yuxi.shared.datetime import utc_now


class ArchiveRepository:
    """统一读取档案摘要和清理策略，具体状态由所属领域写入。"""

    def __init__(self, db: AsyncSession):
        """绑定由调用方管理事务的数据库会话。"""
        self.db = db

    async def list_for_user(self, uid: str, *, kind: str, project_id: str | None, query: str) -> list:
        """读取本人符合筛选的归档摘要，按归档时间稳定排列。"""
        entries = _archive_entries(uid)
        statement = (
            select(entries, Project.name.label("project_name"), Project.status.label("project_status"))
            .join(Project, and_(Project.id == entries.c.project_id, Project.uid == entries.c.uid))
            .order_by(entries.c.archived_at.desc(), entries.c.kind, entries.c.id)
        )
        if kind != "all":
            statement = statement.where(entries.c.kind == kind)
        if project_id is not None:
            statement = statement.where(entries.c.project_id == project_id)
        if query:
            statement = statement.where(entries.c.title.icontains(query, autoescape=True))
        return list((await self.db.execute(statement)).all())

    async def list_projects_for_user(self, uid: str) -> list:
        """列出本人可选项目和仍保留归档条目的具名历史项目。"""
        entries = _archive_entries(uid)
        statement = (
            select(Project.id, Project.name, Project.status)
            .where(
                Project.uid == uid,
                Project.name.is_not(None),
                (Project.status == "active") | Project.id.in_(select(entries.c.project_id)),
            )
            .order_by(Project.status, Project.name, Project.id)
        )
        return list((await self.db.execute(statement)).all())

    async def get_retention_days(self, uid: str, *, lock: bool = False) -> int | None:
        """读取本人周期。清理前加锁复核，避免越过刚保存的保留设置。"""
        statement = select(UserConfig.archive_retention_days).where(UserConfig.uid == uid)
        if lock:
            statement = statement.with_for_update()
        return await self.db.scalar(statement)

    async def set_retention_days(self, uid: str, days: int | None) -> None:
        """写入单项设置，保留同一行上的 Memory 选项。"""
        now = utc_now()
        statement = insert(UserConfig).values(uid=uid, archive_retention_days=days, enable_memory=True, created_at=now, updated_at=now)
        await self.db.execute(
            statement.on_conflict_do_update(index_elements=[UserConfig.uid], set_={"archive_retention_days": days, "updated_at": now})
        )

    async def list_expired(self, now: datetime) -> list:
        """读取配置了有限周期且已到期的归档标识。"""
        entries = _archive_entries()
        cutoff = literal(now, type_=DateTime(timezone=True)) - UserConfig.archive_retention_days * text("interval '24 hours'")
        result = await self.db.execute(
            select(entries.c.uid, entries.c.kind, entries.c.id, entries.c.archived_at)
            .join(UserConfig, UserConfig.uid == entries.c.uid)
            .join(User, and_(User.uid == entries.c.uid, User.is_deleted == 0))
            .where(entries.c.archived_at <= cutoff)
            .order_by(entries.c.archived_at, entries.c.kind, entries.c.id)
        )
        return list(result.all())


# 统一摘要列后合并查询，用户边界应用于每个领域的源记录。
def _archive_entries(uid: str | None = None):
    """返回按当前归档状态读取的三类条目。"""
    threads = select(
        literal("thread").label("kind"),
        Session.thread_id.label("id"),
        Session.uid,
        Session.project_id,
        func.coalesce(func.nullif(Session.title, ""), "未命名对话").label("title"),
        Session.created_at,
        Session.archived_at,
    ).where(Session.app_id.is_(None), Session.status == "archived", Session.archived_at.is_not(None))
    schedules = select(
        literal("schedule").label("kind"),
        ScheduledAgentJob.id,
        ScheduledAgentJob.uid,
        ScheduledAgentJob.project_id,
        ScheduledAgentJob.name.label("title"),
        ScheduledAgentJob.created_at,
        ScheduledAgentJob.archived_at,
    ).where(ScheduledAgentJob.archived_at.is_not(None), ScheduledAgentJob.deleted_at.is_(None))
    deliverables = (
        select(
            literal("deliverable").label("kind"),
            Deliverable.id,
            Deliverable.uid,
            Session.project_id,
            Deliverable.name.label("title"),
            Deliverable.created_at,
            Deliverable.archived_at,
        )
        .join(Session, and_(Session.thread_id == Deliverable.thread_id, Session.uid == Deliverable.uid, Session.app_id.is_(None)))
        .where(Deliverable.app_id.is_(None), Deliverable.archived_at.is_not(None), Deliverable.deleted_at.is_(None))
    )
    if uid is not None:
        threads = threads.where(Session.uid == uid)
        schedules = schedules.where(ScheduledAgentJob.uid == uid)
        deliverables = deliverables.where(Deliverable.uid == uid)
    return union_all(threads, schedules, deliverables).subquery()
