"""显式升级个人成果目录及归档状态。"""

import asyncio

from sqlalchemy import text

from zs.infrastructure.postgres.manager import PostgresManager, pg_manager
from zs.infrastructure.postgres.models import load_models
from zs.infrastructure.postgres.schema import get_schema_versions
from zs.migrations.schema import schema_migration_lock


# 使用 manager 的数据库连接升级成果结构，成功后返回 None。
async def upgrade_workspace_deliverables_schema(manager: PostgresManager) -> None:
    """在单一事务中升级成果表和业务版本。"""
    load_models()
    from zs.modules.workspace.models import Deliverable

    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == {"business": 5, "knowledge": 3}:
            return
        if versions not in ({"business": 3, "knowledge": 3}, {"business": 4, "knowledge": 3}):
            raise RuntimeError(f"成果目录升级只支持 business=3 或 4、knowledge=3，当前为 {versions}")

        async with manager.async_engine.begin() as conn:
            if versions["business"] == 3:
                exists = await conn.scalar(text("SELECT to_regclass('workspace_deliverables') IS NOT NULL"))
                if exists:
                    raise RuntimeError("发现未版本化成果表，请先审计结构，禁止只修改版本号")
                await conn.run_sync(Deliverable.__table__.create)
            else:
                await conn.execute(text("ALTER TABLE workspace_deliverables ADD COLUMN archived boolean NOT NULL DEFAULT false"))
            await conn.execute(
                text("UPDATE zs_schema_migrations SET version = 5, applied_at = CURRENT_TIMESTAMP WHERE domain = 'business'")
            )


async def main() -> None:
    """供部署维护窗口显式执行成果结构升级。"""
    pg_manager.initialize()
    try:
        await upgrade_workspace_deliverables_schema(pg_manager)
    finally:
        await pg_manager.close()


if __name__ == "__main__":
    asyncio.run(main())
