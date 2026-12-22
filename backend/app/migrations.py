"""Small forward-only schema migrations for existing installations.

The project intentionally stays migration-framework-free.  SQLite only supports
a limited set of ALTER TABLE operations, but adding nullable columns is enough
for this release.  Fresh databases are created by SQLAlchemy and need no work.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect, select
from sqlalchemy.engine import Connection

from .database import SessionLocal, engine
from .models import Module
from .scheduling import ScheduleError, normalize_legacy_cycle

logger = logging.getLogger(__name__)

_LEGACY_COLUMNS: dict[str, str] = {
    "default_start_time": "VARCHAR(5)",
    "default_end_time": "VARCHAR(5)",
    "default_repeat_cycle": "VARCHAR(20)",
    "default_repeat_sub_value": "VARCHAR(10)",
    "start_time": "VARCHAR(5)",
    "end_time": "VARCHAR(5)",
    "repeat_cycle": "VARCHAR(20)",
    "repeat_sub_value": "VARCHAR(10)",
    "multi_account": "BOOLEAN",
    "push_enabled": "BOOLEAN",
    "accounts_encrypted": "TEXT",
    "push_independent": "BOOLEAN",
    "push_unified": "BOOLEAN",
    "icon_source": "VARCHAR(16) DEFAULT 'url'",
    "icon_data": "TEXT",
    "directory_name": "VARCHAR(80)",
    "legacy_key": "VARCHAR(80)",
}


def _legacy_window(cron: str | None) -> tuple[str, str]:
    parts = (cron or "").split()
    if len(parts) == 5 and parts[0].isdigit() and parts[1].isdigit():
        minute = int(parts[0])
        hour = int(parts[1])
        if 0 <= minute <= 59 and 0 <= hour <= 23:
            start = hour * 60 + minute
            end = min(23 * 60 + 59, start + 60)
            if end <= start:
                start = max(0, end - 1)
            return (
                f"{start // 60:02d}:{start % 60:02d}",
                f"{end // 60:02d}:{end % 60:02d}",
            )
    return "08:00", "10:00"


def _add_retry_group_columns(connection: Connection) -> None:
    """Leave unlinked history intact: a business date can contain many retry groups."""
    inspector = inspect(connection)
    for table in ("execution_logs", "module_retries"):
        if inspector.has_table(table) and not any(
            column["name"] == "retry_group_id" for column in inspector.get_columns(table)
        ):
            connection.exec_driver_sql(f'ALTER TABLE "{table}" ADD COLUMN retry_group_id VARCHAR(32)')


async def migrate_schema() -> None:
    """Upgrade existing retry tables and apply legacy SQLite migrations."""
    async with engine.begin() as connection:
        await connection.run_sync(_add_retry_group_columns)
        if engine.dialect.name != "sqlite":
            return

        result = await connection.exec_driver_sql("PRAGMA table_info(modules)")
        columns = {row[1] for row in result.fetchall()}
        added: list[str] = []
        for name, ddl_type in _LEGACY_COLUMNS.items():
            if name in columns:
                continue
            await connection.exec_driver_sql(
                f'ALTER TABLE modules ADD COLUMN "{name}" {ddl_type}'
            )
            added.append(name)
        if added:
            logger.info("数据库迁移：为 modules 添加字段 %s", ", ".join(added))

        result = await connection.exec_driver_sql("PRAGMA table_info(push_config)")
        config_columns = {row[1] for row in result.fetchall()}
        for name, ddl in (
            ("unified_timeout_enabled", "BOOLEAN NOT NULL DEFAULT 0"),
            ("unified_timeout_time", "VARCHAR(5) NOT NULL DEFAULT '23:30'"),
        ):
            if config_columns and name not in config_columns:
                await connection.exec_driver_sql(
                    f'ALTER TABLE push_config ADD COLUMN "{name}" {ddl}'
                )
        result = await connection.exec_driver_sql("PRAGMA table_info(push_batches)")
        batch_columns = {row[1] for row in result.fetchall()}
        for name, ddl in (
            ("timeout_count", "INTEGER NOT NULL DEFAULT 0"),
            ("trigger_at", "DATETIME"),
            ("timeout_at", "DATETIME"),
            ("timeout_attempted_at", "DATETIME"),
        ):
            if batch_columns and name not in batch_columns:
                await connection.exec_driver_sql(
                    f'ALTER TABLE push_batches ADD COLUMN "{name}" {ddl}'
                )

        # SQLite cannot add a CHECK constraint in-place; triggers enforce the
        # same invariant for existing databases.
        await connection.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS trg_push_batches_status_ins "
            "BEFORE INSERT ON push_batches "
            "WHEN NEW.status NOT IN ('pending','sent','failed','timeout','noop','expired') "
            "BEGIN SELECT RAISE(ABORT, 'invalid push_batches.status'); END"
        )
        await connection.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS trg_push_batches_status_upd "
            "BEFORE UPDATE OF status ON push_batches "
            "WHEN NEW.status NOT IN ('pending','sent','failed','timeout','noop','expired') "
            "BEGIN SELECT RAISE(ABORT, 'invalid push_batches.status'); END"
        )

        result = await connection.exec_driver_sql("PRAGMA table_info(push_batches)")
        batch_columns = {row[1] for row in result.fetchall()}
        if "deadline_at" in batch_columns:
            # SQLite >= 3.35 supports DROP COLUMN.  The old column is unused
            # since the trigger/timeout model replaced max-wait deadlines.
            await connection.exec_driver_sql(
                "ALTER TABLE push_batches DROP COLUMN deadline_at"
            )
            logger.info("数据库迁移：删除 push_batches.deadline_at")

        result = await connection.exec_driver_sql("PRAGMA table_info(users)")
        user_columns = {row[1] for row in result.fetchall()}
        if user_columns and "developer_mode_enabled" not in user_columns:
            await connection.exec_driver_sql(
                "ALTER TABLE users ADD COLUMN developer_mode_enabled BOOLEAN NOT NULL DEFAULT 0"
            )
            logger.info("数据库迁移：为 users 添加 developer_mode_enabled")

        # Push tables were introduced in the same release line; add columns
        # for databases that already have them from an earlier RC build.
        for table, columns in (  # type: ignore[assignment]  # TODO(v1.0.3): fix typing
            ("push_batches", {"idempotency_key": "VARCHAR(120)"}),
            ("push_records", {"idempotency_key": "VARCHAR(160)"}),
        ):
            result = await connection.exec_driver_sql(f"PRAGMA table_info({table})")
            existing = {row[1] for row in result.fetchall()}
            if not existing:
                continue
            for name, ddl_type in columns.items():  # type: ignore[attr-defined]  # TODO(v1.0.3): fix typing
                if name not in existing:
                    await connection.exec_driver_sql(
                        f'ALTER TABLE {table} ADD COLUMN "{name}" {ddl_type}'
                    )
            await connection.exec_driver_sql(
                f'CREATE UNIQUE INDEX IF NOT EXISTS "ix_{table}_{list(columns)[0]}" '
                f'ON {table} ("{list(columns)[0]}")'
            )
    async with SessionLocal() as db:
        rows = (await db.execute(select(Module))).scalars().all()
        changed = 0
        migrated_cycles: list[str] = []
        for row in rows:
            legacy_start, legacy_end = _legacy_window(row.cron)
            row_changed = False
            if not row.start_time:
                row.start_time = legacy_start
                row_changed = True
            if not row.end_time:
                row.end_time = legacy_end
                row_changed = True
            if not row.repeat_cycle:
                row.repeat_cycle = "daily"
                row_changed = True
            if not row.default_start_time:
                row.default_start_time = row.start_time
                row_changed = True
            if not row.default_end_time:
                row.default_end_time = row.end_time
                row_changed = True
            if not row.default_repeat_cycle:
                row.default_repeat_cycle = row.repeat_cycle
                row_changed = True
            if row.multi_account is None:
                row.multi_account = False
                row_changed = True
            if row.push_enabled is None:
                row.push_enabled = False
                row_changed = True
            if row.push_independent is None:
                row.push_independent = bool(row.push_enabled)
                row_changed = True
            if row.push_unified is None:
                row.push_unified = False
                row_changed = True

            old_cycle = row.repeat_cycle or "daily"
            old_sub = row.repeat_sub_value
            try:
                new_cycle, new_sub = normalize_legacy_cycle(old_cycle, old_sub)
            except ScheduleError:
                logger.warning(
                    "旧周期迁移失败：模块 %s 的周期 %s 无效，降级为每月 1 日",
                    row.key,
                    old_cycle,
                )
                new_cycle, new_sub = "monthly", "1"
            if new_cycle != old_cycle or row.repeat_sub_value != new_sub:
                if old_cycle in {"half_month", "quarterly"}:
                    migrated_cycles.append(f"{row.key}: {old_cycle} -> {new_cycle}/{new_sub}")
                row.repeat_cycle = new_cycle
                row.repeat_sub_value = new_sub
                row_changed = True

            old_default_cycle = row.default_repeat_cycle or "daily"
            old_default_sub = row.default_repeat_sub_value
            try:
                new_default_cycle, new_default_sub = normalize_legacy_cycle(
                    old_default_cycle, old_default_sub
                )
            except ScheduleError:
                new_default_cycle, new_default_sub = "monthly", "1"
            if (
                new_default_cycle != old_default_cycle
                or row.default_repeat_sub_value != new_default_sub
            ):
                if old_default_cycle in {"half_month", "quarterly"}:
                    migrated_cycles.append(
                        f"{row.key} default: {old_default_cycle} -> "
                        f"{new_default_cycle}/{new_default_sub}"
                    )
                row.default_repeat_cycle = new_default_cycle
                row.default_repeat_sub_value = new_default_sub
                row_changed = True

            if row_changed:
                changed += 1
        if migrated_cycles:
            logger.warning("旧周期迁移：%s", "；".join(migrated_cycles))
        if changed:
            await db.commit()
            logger.info("数据库迁移：已补齐 %s 个模块的随机调度字段", changed)
