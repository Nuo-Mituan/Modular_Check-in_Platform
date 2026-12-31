"""Small forward-only schema migrations for existing installations.

The project intentionally stays migration-framework-free. SQLite migrations
use ALTER TABLE where supported and a transactional rebuild for execution IDs.
Fresh databases are created by SQLAlchemy.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime

from sqlalchemy import inspect, select
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection

from .config import settings
from .database import SessionLocal, engine
from .models import SQLITE_EXECUTION_OWNER_GUARDS, ExecutionLog, Module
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
    "execution_timeout_seconds": "INTEGER DEFAULT 300",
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


def _started_at_epoch(value: object) -> tuple[str, int]:
    """Return a local ISO timestamp and epoch for a legacy execution row."""
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            parsed = None
    if parsed is None:
        parsed = datetime.now(settings.timezone_info)
        logger.warning("TD-19 回填无法解析 started_at=%r，使用迁移时刻", value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=settings.timezone_info)
    local = parsed.astimezone(settings.timezone_info)
    return local.isoformat(timespec="microseconds"), int(local.timestamp())


async def _migrate_td19_output(connection) -> None:
    """Backfill legacy output, then drop the column and rebuild SQLite."""
    dialect = engine.dialect.name
    if dialect == "sqlite":
        result = await connection.exec_driver_sql("PRAGMA table_info(execution_logs)")
        columns = {row[1] for row in result.fetchall()}
    else:
        result = await connection.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns WHERE table_name='execution_logs'"
        )
        columns = {row[0] for row in result.fetchall()}
    if "output" not in columns:
        return
    placeholder = "?" if dialect == "sqlite" else "%s"
    rows = await connection.exec_driver_sql(
        "SELECT id, module_key, output, started_at FROM execution_logs "
        "WHERE output IS NOT NULL AND output <> ''"
    )
    await _backfill_td19_rows(connection, placeholder, rows.fetchall())
    if dialect == "sqlite":
        await _rebuild_td19_sqlite(connection)
    else:
        await connection.exec_driver_sql("ALTER TABLE execution_logs DROP COLUMN output")
    logger.info("数据库迁移：TD-19 已回填 execution_logs.output 并删除列")


async def _backfill_td19_rows(connection, placeholder: str, rows) -> None:
    """Backfill legacy execution outputs into ring_logs."""
    for log_id, module_key, text, started_at in rows:
        existing = await connection.exec_driver_sql(
            f"SELECT 1 FROM ring_logs WHERE ref_type='execution' AND ref_id={placeholder} LIMIT 1",
            (log_id,),
        )
        if existing.fetchone():
            continue
        state = await connection.exec_driver_sql("SELECT next_seq FROM ring_state WHERE id=1")
        row = state.fetchone()
        if row is None:
            seq = 1
            await connection.exec_driver_sql("INSERT INTO ring_state (id, next_seq) VALUES (1, 2)")
        else:
            seq = int(row[0])
            await connection.exec_driver_sql(
                f"UPDATE ring_state SET next_seq={placeholder} WHERE id=1", (seq + 1,)
            )
        created, epoch = _started_at_epoch(started_at)
        await connection.exec_driver_sql(
            f"INSERT INTO ring_logs (seq, scope_type, scope_key, category, level, text, byte_size, created_at, created_at_epoch, ref_type, ref_id) VALUES ({','.join([placeholder] * 11)})",
            (seq, "module", module_key or "unknown", "execution", "OUT", text, len(text.encode("utf-8")), created, epoch, "execution", log_id),
        )



async def _sqlite_execution_sequence(connection: AsyncConnection) -> int | None:
    return (await connection.exec_driver_sql(
        "SELECT seq FROM sqlite_sequence WHERE name='execution_logs'"
    )).scalar_one_or_none()


async def _advance_execution_sequence(connection: AsyncConnection, minimum: int) -> None:
    """The table swap may create a lower counter or leave no counter at all."""
    sequence = await _sqlite_execution_sequence(connection)
    if sequence is None:
        await connection.exec_driver_sql(
            "INSERT INTO sqlite_sequence(name, seq) VALUES ('execution_logs', ?)", (minimum,)
        )
    elif sequence < minimum:
        await connection.exec_driver_sql(
            "UPDATE sqlite_sequence SET seq=? WHERE name='execution_logs'", (minimum,)
        )


async def _rebuild_td19_sqlite(connection: AsyncConnection) -> None:
    """Rebuild the history table once for legacy output or reusable row IDs."""
    info = await connection.exec_driver_sql("PRAGMA table_xinfo(execution_logs)")
    columns = {row[1] for row in info}
    unknown = columns - set(ExecutionLog.__table__.columns.keys()) - {"output"}
    if unknown:
        raise RuntimeError(f"Cannot migrate unknown execution_logs columns: {sorted(unknown)}")
    if "retry_group_id" not in columns:
        await connection.exec_driver_sql(
            "ALTER TABLE execution_logs ADD COLUMN retry_group_id VARCHAR(32)"
        )
    # Preserve locally added indexes and triggers across the table swap.
    extra_ddl = (await connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE tbl_name='execution_logs' "
        "AND type IN ('index', 'trigger') AND sql IS NOT NULL"
    )).scalars().all()
    await connection.exec_driver_sql(
        """CREATE TABLE execution_logs_new (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            module_id INTEGER NOT NULL,
            module_key VARCHAR(80) NOT NULL,
            module_name VARCHAR(120) NOT NULL,
            trigger_type VARCHAR(16) NOT NULL,
            status VARCHAR(16) NOT NULL,
            message TEXT,
            started_at DATETIME NOT NULL,
            finished_at DATETIME,
            duration_ms INTEGER,
            retry_group_id VARCHAR(32),
            FOREIGN KEY(module_id) REFERENCES modules (id) ON DELETE CASCADE
        )"""
    )
    await connection.exec_driver_sql(
        """INSERT INTO execution_logs_new
           (id, module_id, module_key, module_name, trigger_type, status, message,
            started_at, finished_at, duration_ms, retry_group_id)
           SELECT id, module_id, module_key, module_name, trigger_type, status, message,
                  started_at, finished_at, duration_ms, retry_group_id
           FROM execution_logs"""
    )
    # Creating the replacement guarantees sqlite_sequence exists, even if
    # the original table did not use AUTOINCREMENT. DROP loses the old row.
    issued = await _sqlite_execution_sequence(connection)
    await connection.exec_driver_sql("DROP TABLE execution_logs")
    await connection.exec_driver_sql("ALTER TABLE execution_logs_new RENAME TO execution_logs")
    if issued is not None:
        await _advance_execution_sequence(connection, issued)
    for ddl in extra_ddl:
        await connection.exec_driver_sql(ddl)
    for name, columns_sql in (
        ("ix_execution_logs_module_id", "module_id"),
        ("ix_execution_logs_module_key", "module_key"),
        ("ix_execution_logs_status", "status"),
        ("ix_execution_logs_module_started", "module_id, started_at"),
        ("ix_execution_logs_started", "started_at"),
    ):
        await connection.exec_driver_sql(
            f'CREATE INDEX IF NOT EXISTS "{name}" ON execution_logs ({columns_sql})'
        )
    foreign_key_violations = (
        await connection.exec_driver_sql("PRAGMA foreign_key_check")
    ).fetchall()
    indexes = {
        row[1]
        for row in (
            await connection.exec_driver_sql("PRAGMA index_list(execution_logs)")
        ).fetchall()
    }
    expected_indexes = {
        "ix_execution_logs_module_id",
        "ix_execution_logs_module_key",
        "ix_execution_logs_status",
        "ix_execution_logs_module_started",
        "ix_execution_logs_started",
    }
    if foreign_key_violations:
        raise RuntimeError(f"TD-19 migration foreign key violations: {foreign_key_violations[:3]}")
    if not expected_indexes.issubset(indexes):
        raise RuntimeError(f"TD-19 migration missing indexes: {sorted(expected_indexes - indexes)}")



async def _reserve_execution_ids(connection: AsyncConnection) -> None:
    """Keep issued IDs above both the history and any pre-upgrade ring references."""
    ddl = (await connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='execution_logs'"
    )).scalar_one()
    if "AUTOINCREMENT" not in ddl.upper():
        # SQLite cannot add AUTOINCREMENT with ALTER COLUMN.
        await _rebuild_td19_sqlite(connection)
    highest = (await connection.exec_driver_sql(
        "SELECT MAX(ref_id) FROM ring_logs WHERE ref_type='execution'"
    )).scalar_one()
    if highest is not None:
        await _advance_execution_sequence(connection, highest)


async def _reserve_owner_ids(connection: AsyncConnection, table: str) -> None:
    """Preserve legacy columns, constraints, indexes and triggers during the PK upgrade."""
    ddl = (await connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    )).scalar_one()
    if "AUTOINCREMENT" not in ddl.upper():
        # SQLite has no ALTER COLUMN for an INTEGER PRIMARY KEY. Change only
        # that declaration, leaving any local extensions to the table intact.
        ddl = re.sub(r',\s*PRIMARY\s+KEY\s*\(\s*"?id"?\s*\)', "", ddl, count=1, flags=re.I)
        ddl, changed = re.subn(
            r'([,(]\s*"?id"?\s+INTEGER)(?:\s+NOT NULL)?(?:\s+PRIMARY KEY)?(?=\s*[,)])',
            r'\1 NOT NULL PRIMARY KEY AUTOINCREMENT', ddl, count=1, flags=re.I,
        )
        if not changed:
            raise RuntimeError(f"无法识别 {table} 的旧主键，已停止迁移")
        extras = (await connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE tbl_name=? "
            "AND type IN ('index','trigger') AND sql IS NOT NULL", (table,)
        )).scalars().all()
        await connection.exec_driver_sql(f"ALTER TABLE {table} RENAME TO {table}_old_ids")
        await connection.exec_driver_sql(ddl)
        await connection.exec_driver_sql(f"INSERT INTO {table} SELECT * FROM {table}_old_ids")
        await connection.exec_driver_sql(f"DROP TABLE {table}_old_ids")
        for sql in extras:
            await connection.exec_driver_sql(sql)

    # A deleted owner can still be referenced by a historical receipt.
    ref = "module_id" if table == "modules" else "supplement_group_id"
    columns = await connection.exec_driver_sql("PRAGMA table_info(push_records)")
    if ref in {row[1] for row in columns}:
        upper = (await connection.exec_driver_sql(f"SELECT MAX({ref}) FROM push_records")).scalar()
        if upper:
            await connection.exec_driver_sql(
                "INSERT INTO sqlite_sequence(name,seq) SELECT ?,? WHERE NOT EXISTS "
                "(SELECT 1 FROM sqlite_sequence WHERE name=?)", (table, upper, table)
            )
            await connection.exec_driver_sql(
                "UPDATE sqlite_sequence SET seq=? WHERE name=? AND seq<?", (upper, table, upper)
            )


async def _migrate_owner_ids(connection: AsyncConnection) -> None:
    # Only this migration connection suspends FKs. No other writer can
    # interleave during the swap. Keep references pointing at the final names.
    await connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    await connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
    try:
        await connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            for table in ("modules", "module_groups"):
                await _reserve_owner_ids(connection, table)
            removed = await connection.exec_driver_sql(
                "DELETE FROM module_schedules WHERE NOT EXISTS "
                "(SELECT 1 FROM modules WHERE modules.id=module_schedules.module_id)"
            )
            if removed.rowcount:
                logger.warning("迁移已清理 %s 条无所属模块的计划", removed.rowcount)
            problems = (await connection.exec_driver_sql("PRAGMA foreign_key_check")).fetchmany(3)
            if problems:
                raise RuntimeError(f"数据库存在未解决的外键冲突：{problems}")
            await connection.exec_driver_sql("COMMIT")
        except BaseException:
            await connection.exec_driver_sql("ROLLBACK")
            raise
    finally:
        await connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
        await connection.exec_driver_sql("PRAGMA foreign_keys=ON")


async def _run_sqlite_td19(connection: AsyncConnection) -> None:
    """Run TD-19 rebuild with PRAGMA toggled outside the SQLite transaction."""
    await connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    try:
        await connection.exec_driver_sql("BEGIN")
        await _migrate_td19_output(connection)
        await _reserve_execution_ids(connection)
        await connection.exec_driver_sql("COMMIT")
    except (Exception, asyncio.CancelledError):
        await connection.exec_driver_sql("ROLLBACK")
        raise
    finally:
        await connection.exec_driver_sql("PRAGMA foreign_keys=ON")


async def _migrate_execution_owners(connection: AsyncConnection) -> None:
    """Reject ambiguous history before installing the same guards as create_all."""
    conflicts = (
        await connection.exec_driver_sql(
            "SELECT m.module_id, GROUP_CONCAT(m.group_id) FROM module_group_members AS m "
            "JOIN module_groups AS g ON g.id = m.group_id WHERE g.type = 'execution' "
            "GROUP BY m.module_id HAVING COUNT(*) > 1 ORDER BY m.module_id"
        )
    ).all()
    if conflicts:
        details = "；".join(
            f"module_id={module_id}, group_ids={','.join(sorted(ids.split(','), key=int))}"
            for module_id, ids in conflicts
        )
        raise RuntimeError(f"执行分组归属冲突，升级已停止。请先备份并核对成员关系：{details}")
    for ddl in SQLITE_EXECUTION_OWNER_GUARDS:
        await connection.exec_driver_sql(ddl)


async def migrate_schema() -> None:
    """Apply forward-only schema migrations."""
    if engine.dialect.name == "sqlite":
        # The conflict check and guard installation must see the same snapshot.
        # Run before the other upgrades, including the execution history swap.
        async with engine.begin() as connection:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            await _migrate_execution_owners(connection)
        # PRAGMA foreign_keys is a no-op inside a transaction.
        async with engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            await _migrate_owner_ids(connection)
            await _run_sqlite_td19(connection)
    else:
        async with engine.begin() as connection:
            await _migrate_td19_output(connection)
            await connection.run_sync(_add_retry_group_columns)
            await connection.run_sync(_add_supplement_columns)
            if engine.dialect.name == "postgresql":
                await _ensure_outbox_retention_index(connection)
    if engine.dialect.name != "sqlite":
        return

    async with engine.begin() as connection:
        await connection.run_sync(_add_retry_group_columns)
        await _migrate_module_columns(connection)
        await _migrate_push_columns(connection)
        await _migrate_group_columns(connection)
        await _migrate_user_columns(connection)
        await _migrate_idempotency_columns(connection)
        await connection.run_sync(_add_supplement_columns)
    await _migrate_legacy_cycles()


def _add_supplement_columns(connection: Connection) -> None:
    """Keep historical channels intact. Never infer a destination from current settings."""
    inspector = inspect(connection)
    timestamp = "TIMESTAMP WITHOUT TIME ZONE" if connection.dialect.name == "postgresql" else "DATETIME"
    if inspector.has_table("push_pool") and not any(
        c["name"] == "owner_created_at" for c in inspector.get_columns("push_pool")
    ):
        connection.exec_driver_sql(f"ALTER TABLE push_pool ADD COLUMN owner_created_at {timestamp}")
    if not inspector.has_table("push_records"):
        return
    existing = {column["name"] for column in inspector.get_columns("push_records")}
    columns = {
        "config_revision": "VARCHAR(64)", "supplement_group_id": "INTEGER",
        "supplement_pool_id": "INTEGER", "claim_token": "VARCHAR(64)",
        "claimed_at": timestamp, "next_attempt_at": timestamp, "owner_created_at": timestamp,
    }
    for name, ddl in columns.items():
        if name not in existing:
            connection.exec_driver_sql(f'ALTER TABLE push_records ADD COLUMN "{name}" {ddl}')


def _add_retry_group_columns(connection: Connection) -> None:
    """Keep existing logs and pending retries when adding retry history links."""
    inspector = inspect(connection)
    for table in ("execution_logs", "module_retries"):
        if inspector.has_table(table) and not any(
            column["name"] == "retry_group_id" for column in inspector.get_columns(table)
        ):
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN retry_group_id VARCHAR(32)")


async def _migrate_module_columns(connection) -> None:
    """Add legacy module columns."""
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
    await connection.exec_driver_sql(
        "UPDATE modules SET execution_timeout_seconds=300 "
        "WHERE execution_timeout_seconds IS NULL"
    )


async def _migrate_group_columns(connection) -> None:
    """Add group scheduling/push fields and the push-pool group link."""
    for table, columns in (
        (
            "module_groups",
            (
                ("description", "TEXT NOT NULL DEFAULT ''"),
                ("start_time", "VARCHAR(5) NOT NULL DEFAULT '08:00'"),
                ("end_time", "VARCHAR(5) NOT NULL DEFAULT '09:00'"),
                ("repeat_cycle", "VARCHAR(20) NOT NULL DEFAULT 'daily'"),
                ("repeat_sub_value", "VARCHAR(10) NOT NULL DEFAULT ''"),
                ("push_unified", "BOOLEAN NOT NULL DEFAULT 0"),
                ("push_independent", "BOOLEAN NOT NULL DEFAULT 0"),
                ("last_scheduled_run_at", "DATETIME"),
            ),
        ),
        (
            "push_pool",
            (("group_id", "INTEGER"),),
        ),
    ):
        result = await connection.exec_driver_sql(f"PRAGMA table_info({table})")
        existing = {row[1] for row in result.fetchall()}
        for name, ddl in columns:
            if existing and name not in existing:
                await connection.exec_driver_sql(
                    f'ALTER TABLE {table} ADD COLUMN "{name}" {ddl}'
                )
    await connection.exec_driver_sql(
        "UPDATE module_groups SET start_time=execute_time, end_time=execute_time "
        "WHERE execute_time IS NOT NULL AND execute_time <> '' "
        "AND start_time='08:00' AND end_time='09:00'"
    )


async def _ensure_outbox_retention_index(connection: AsyncConnection) -> None:
    await connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_push_outbox_retention "
        "ON push_outbox (status, processed_at, id)"
    )


async def _migrate_push_columns(connection) -> None:
    """Add push batch/config columns and guards."""
    result = await connection.exec_driver_sql("PRAGMA table_info(push_outbox)")
    outbox_columns = {row[1] for row in result.fetchall()}
    for name, ddl in (
        ("level", "VARCHAR(16) NOT NULL DEFAULT 'INFO'"),
        ("batch_id", "INTEGER"),
        ("claim_token", "VARCHAR(64)"),
        ("claimed_at", "DATETIME"),
        ("audit_seq", "INTEGER"),
        ("processed_at", "DATETIME"),
    ):
        if outbox_columns and name not in outbox_columns:
            await connection.exec_driver_sql(
                f'ALTER TABLE push_outbox ADD COLUMN "{name}" {ddl}'
            )
    if outbox_columns:
        await _ensure_outbox_retention_index(connection)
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
        ("delivery_started_at", "DATETIME"),
        ("delivery_claim_token", "VARCHAR(64)"),
    ):
        if batch_columns and name not in batch_columns:
            await connection.exec_driver_sql(
                f'ALTER TABLE push_batches ADD COLUMN "{name}" {ddl}'
            )

    # Old writers retained tokens even after finalization. Do not free an
    # interrupted fallback that began after the primary failure was saved.
    if {"status", "flushed_at"} <= batch_columns:
        await connection.exec_driver_sql(
            "UPDATE push_batches SET delivery_started_at=NULL, delivery_claim_token=NULL "
            "WHERE status!='pending' AND delivery_started_at IS NOT NULL "
            "AND flushed_at >= delivery_started_at"
        )
    # A failed fallback used to delete its rows without marking them cleared.
    # Only repair the flag when the detail table confirms that loss.
    if {"status", "cycle_id", "details_cleared"} <= batch_columns:
        result = await connection.exec_driver_sql("PRAGMA table_info(push_pool)")
        if "cycle_id" in {row[1] for row in result.fetchall()}:
            await connection.exec_driver_sql(
                "UPDATE push_batches SET details_cleared=1 "
                "WHERE status='failed' AND timeout_attempted_at IS NOT NULL "
                "AND delivery_started_at IS NULL AND details_cleared=0 "
                "AND NOT EXISTS (SELECT 1 FROM push_pool p WHERE p.cycle_id=push_batches.cycle_id)"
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


async def _migrate_user_columns(connection) -> None:
    """Add user developer-mode column."""
    result = await connection.exec_driver_sql("PRAGMA table_info(users)")
    user_columns = {row[1] for row in result.fetchall()}
    if user_columns and "developer_mode_enabled" not in user_columns:
        await connection.exec_driver_sql(
            "ALTER TABLE users ADD COLUMN developer_mode_enabled BOOLEAN NOT NULL DEFAULT 0"
        )
        logger.info("数据库迁移：为 users 添加 developer_mode_enabled")


async def _migrate_idempotency_columns(connection) -> None:
    """Add unique idempotency keys."""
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


def _migrate_legacy_row(row):
    """Mutate one module row; return (changed, migration audit strings)."""
    legacy_start, legacy_end = _legacy_window(row.cron)
    row_changed = False
    migrated_cycles: list[str] = []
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

    return row_changed, migrated_cycles


async def _migrate_legacy_cycles() -> None:
    """Backfill legacy scheduling fields/cycles."""
    async with SessionLocal() as db:
        rows = (await db.execute(select(Module))).scalars().all()
        changed = 0
        migrated_cycles: list[str] = []
        for row in rows:
            row_changed, row_migrations = _migrate_legacy_row(row)
            migrated_cycles.extend(row_migrations)
            if row_changed:
                changed += 1
        if migrated_cycles:
            logger.warning("旧周期迁移：%s", "；".join(migrated_cycles))
        if changed:
            await db.commit()
            logger.info("数据库迁移：已补齐 %s 个模块的随机调度字段", changed)
