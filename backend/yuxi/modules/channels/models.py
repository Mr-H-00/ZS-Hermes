"""频道配置、连接观测及外部会话映射。"""

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text

from yuxi.infrastructure.postgres.base import JSON_VALUE, BusinessBase
from yuxi.shared.datetime import utc_now


class Channel(BusinessBase):
    """用户所有的单个平台机器人及其持久配置。"""

    __tablename__ = "messaging_channels"

    id = Column(String(36), primary_key=True)
    uid = Column(ForeignKey("users.uid", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String(16), nullable=False)
    name = Column(String(120), nullable=False)
    agent_id = Column(String(128), nullable=True)
    project_id = Column(String(36), nullable=True)
    approval_mode = Column(String(20), nullable=True)
    enabled = Column(Boolean, nullable=False, default=False)
    settings = Column(JSON_VALUE, nullable=False, default=dict)
    credentials = Column(Text, nullable=True)
    registration = Column(Text, nullable=True)
    revision = Column(Integer, nullable=False, default=1)
    binding_revision = Column(Integer, nullable=False, default=1)
    status = Column(String(16), nullable=False, default="disabled")
    last_error = Column(String(200), nullable=True)
    observed_at = Column(DateTime(timezone=True), nullable=True)
    logs = Column(JSON_VALUE, nullable=False, default=list)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class ChannelConversation(BusinessBase):
    """单个外部聊天来源当前绑定的智枢会话代数。"""

    __tablename__ = "messaging_channel_conversations"

    channel_id = Column(ForeignKey("messaging_channels.id", ondelete="CASCADE"), primary_key=True)
    chat_key = Column(String(64), primary_key=True)
    generation = Column(Integer, nullable=False, default=0)


class ChannelEvent(BusinessBase):
    """保存已领取的平台事件，避免同一事件重复执行命令或发送回复。"""

    __tablename__ = "messaging_channel_events"

    channel_id = Column(ForeignKey("messaging_channels.id", ondelete="CASCADE"), primary_key=True)
    event_key = Column(String(64), primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, index=True)
