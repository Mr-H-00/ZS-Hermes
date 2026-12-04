"""频道数据的所有者查询与运行态写入。"""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.channels.models import Channel, ChannelConversation, ChannelEvent
from yuxi.modules.identity.models import User
from yuxi.shared.errors import ResourceNotFoundError


async def list_owned(db: AsyncSession, uid: str) -> list[Channel]:
    """列出当前用户的频道。"""
    rows = await db.scalars(select(Channel).where(Channel.uid == uid).order_by(Channel.created_at, Channel.id))
    return list(rows)


async def require_owned(db: AsyncSession, uid: str, channel_id: str, *, lock: bool = False) -> Channel:
    """按当前所有者读取频道，可串行化同一频道的更新。"""
    query = select(Channel).where(Channel.id == channel_id, Channel.uid == uid)
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise ResourceNotFoundError("频道不存在")
    return row


async def list_enabled(db: AsyncSession) -> list[Channel]:
    """列出归属仍有效的已启用频道。"""
    return list(
        await db.scalars(
            select(Channel)
            .join(User, User.uid == Channel.uid)
            .where(Channel.enabled.is_(True), User.is_deleted == 0, User.department_id.is_not(None))
        )
    )


async def live_channel(db: AsyncSession, channel_id: str, revision: int, *, lock: bool = False) -> Channel | None:
    """查找当前配置版本依然允许执行的频道。"""
    query = (
        select(Channel)
        .join(User, User.uid == Channel.uid)
        .where(
            Channel.id == channel_id,
            Channel.revision == revision,
            Channel.enabled.is_(True),
            User.is_deleted == 0,
            User.department_id.is_not(None),
        )
    )
    return await db.scalar(query.with_for_update(of=Channel) if lock else query)


async def claim_event(db: AsyncSession, channel_id: str, event_key: str) -> bool:
    """领取当前频道的单个外部事件，返回是否由本事务首次领取。"""
    statement = insert(ChannelEvent).values(channel_id=channel_id, event_key=event_key).on_conflict_do_nothing()
    return await db.scalar(statement.returning(ChannelEvent.event_key)) is not None


async def conversation_generation(db: AsyncSession, channel_id: str, chat_key: str, *, reset: bool = False) -> int:
    """读取外部会话代数，收到新建会话命令时推进一代。"""
    if reset:
        statement = insert(ChannelConversation).values(channel_id=channel_id, chat_key=chat_key, generation=1)
        return await db.scalar(
            statement.on_conflict_do_update(
                index_elements=[ChannelConversation.channel_id, ChannelConversation.chat_key],
                set_={"generation": ChannelConversation.generation + 1},
            ).returning(ChannelConversation.generation)
        )
    row = await db.get(ChannelConversation, (channel_id, chat_key))
    return row.generation if row else 0
