"""显式为 business 6 安装频道结构。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import PostgresManager, pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import get_schema_versions
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.channels.models import Channel, ChannelConversation, ChannelEvent


async def upgrade_messaging_channels(manager: PostgresManager) -> None:
    """原子创建频道表并推进版本，已完成时安全返回。"""
    load_models()
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == {"business": 7, "knowledge": 3}:
            return
        if versions != {"business": 6, "knowledge": 3}:
            raise RuntimeError(f"频道升级需要 business 6 / knowledge 3，当前为 {versions}")
        async with manager.async_engine.begin() as conn:
            for model in (Channel, ChannelConversation, ChannelEvent):
                await conn.run_sync(model.__table__.create)
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version = 7, applied_at = CURRENT_TIMESTAMP WHERE domain = 'business'")
            )


async def main() -> None:
    """使用当前部署数据库执行频道结构升级。"""
    pg_manager.initialize()
    try:
        await upgrade_messaging_channels(pg_manager)
    finally:
        await pg_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
