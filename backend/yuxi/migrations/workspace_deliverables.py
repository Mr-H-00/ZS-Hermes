"""显式升级个人成果与归档管理结构至 business 6。"""

import asyncio

from sqlalchemy import text

from yuxi.infrastructure.postgres.manager import PostgresManager, pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import BUSINESS_SCHEMA_VERSION, get_schema_versions
from yuxi.migrations.schema import schema_migration_lock


# manager 连接待升级数据库，成功后只提交成果结构和业务版本。
async def upgrade_workspace_deliverables_schema(manager: PostgresManager) -> None:
    """在单一事务中升级归档结构、回填历史状态并推进版本。"""
    load_models()
    from yuxi.modules.workspace.models import Deliverable

    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == {"business": BUSINESS_SCHEMA_VERSION, "knowledge": 3}:
            return
        if versions not in ({"business": 3, "knowledge": 3}, {"business": 4, "knowledge": 3}, {"business": 5, "knowledge": 3}):
            raise RuntimeError(f"归档管理升级只支持 business=3、4 或 5/knowledge=3，当前为 {versions}")

        async with manager.async_engine.begin() as conn:
            if versions["business"] == 3:
                exists = await conn.scalar(text("SELECT to_regclass('workspace_deliverables') IS NOT NULL"))
                if exists:
                    raise RuntimeError("发现未版本化成果表，请先审计结构，禁止只修改版本号")
                await conn.run_sync(Deliverable.__table__.create)
            else:
                if versions["business"] == 4:
                    await conn.execute(text("ALTER TABLE workspace_deliverables ADD COLUMN archive_id uuid"))
                await conn.execute(
                    text(
                        "ALTER TABLE workspace_deliverables ADD COLUMN archived_at timestamptz, ADD COLUMN deleted_at timestamptz, "
                        "ALTER COLUMN saved_path DROP NOT NULL, ADD CONSTRAINT ck_workspace_deliverables_saved_path "
                        "CHECK (saved_path IS NOT NULL OR deleted_at IS NOT NULL)"
                    )
                )
                await conn.execute(text("UPDATE workspace_deliverables SET archived_at = CURRENT_TIMESTAMP WHERE archive_id IS NOT NULL"))
            await conn.execute(text("ALTER TABLE sessions ADD COLUMN archived_at timestamptz"))
            await conn.execute(text("UPDATE sessions SET archived_at = CURRENT_TIMESTAMP WHERE status = 'archived'"))
            await conn.execute(text("ALTER TABLE scheduled_agent_jobs ADD COLUMN archived_at timestamptz"))
            await conn.execute(
                text(
                    "ALTER TABLE user_config ADD COLUMN archive_retention_days integer, "
                    "ADD CONSTRAINT ck_user_config_archive_retention CHECK (archive_retention_days BETWEEN 1 AND 36500)"
                )
            )
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version = :version, applied_at = CURRENT_TIMESTAMP WHERE domain = 'business'"),
                {"version": BUSINESS_SCHEMA_VERSION},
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
