"""Module query/masking helpers moved out of the Router layer."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import Any

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..crypto import (
    EncryptionContext,
    ParameterDecryptionError,
    mask_secret,
    parameter_cipher,
)
from ..models import (
    GROUP_TYPE_EXECUTION, Module, ModuleGroup, ModuleGroupMember, ModuleGroupSchedule, ModuleSchedule,
)
from ..schemas import ModuleOut
from ..timeutils import utcnow
from .ownership import owner_user_id
from .schedules import SCHEDULE_FALLBACK, SCHEDULE_PENDING, current_schedule, module_schedule_period

logger = logging.getLogger(__name__)
# A (module_id, period_start) pair uses two bind parameters, even on older SQLite.
_QUERY_BATCH = 400


def _is_sensitive_spec(spec: dict[str, Any]) -> bool:
    if spec.get("sensitive"):
        return True
    key = str(spec.get("key") or "").lower()
    return spec.get("type") == "password" or key in {
        "password",
        "passwd",
        "pwd",
        "cookie",
        "token",
        "secret",
        "key",
        "api_key",
        "access_token",
        "refresh_token",
        "authorization",
    } or key.endswith(("_token", "_secret", "_key"))


def _mask_params(params: dict[str, Any], schema: list[dict[str, Any]]) -> dict[str, Any]:
    masked = dict(params)
    for spec in schema:
        key = spec.get("key")
        if key in masked and _is_sensitive_spec(spec):
            masked[key] = mask_secret(masked[key])
    return masked


def _mask_accounts(
    accounts: list[dict[str, Any]], schema: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return [
        {
            "id": account.get("id", ""),
            "label": account.get("label", ""),
            "params": _mask_params(account.get("params") or {}, schema),
        }
        for account in accounts
    ]


def _sensitive_only(
    params: dict[str, Any], schema: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        spec["key"]: params[spec["key"]]
        for spec in schema
        if spec.get("key") in params and _is_sensitive_spec(spec)
    }


def _merge_sensitive_params(
    incoming: dict[str, Any],
    stored: dict[str, Any],
    schema: list[dict[str, Any]],
) -> dict[str, Any]:
    merged = dict(incoming)
    for spec in schema:
        key = spec.get("key")
        if key not in merged or not _is_sensitive_spec(spec):
            continue
        previous = stored.get(key)
        if previous in (None, ""):
            continue
        # The API returns a mask.  Keeping the input untouched (or blanking it)
        # preserves the stored secret rather than writing the mask to the DB.
        if merged[key] in (None, "", mask_secret(previous)):
            merged[key] = previous
    return merged


def _merge_sensitive_accounts(
    incoming: list[dict[str, Any]],
    stored: list[dict[str, Any]],
    schema: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_id = {str(item.get("id")): item for item in stored}
    merged: list[dict[str, Any]] = []
    for item in incoming:
        account = {
            "id": item.get("id"),
            "label": item.get("label") or "",
            "params": dict(item.get("params") or {}),
        }
        previous = by_id.get(str(account["id"]))
        if previous:
            account["params"] = _merge_sensitive_params(
                account["params"], previous.get("params") or {}, schema  # type: ignore[arg-type]  # TODO(v1.0.3): fix typing
            )
        merged.append(account)
    return merged


def _safe_account_count(module: Module, encryption_context: EncryptionContext) -> int:
    if not module.multi_account:
        return 1 if module.params_encrypted else 0
    if not module.accounts_encrypted:
        return 1 if module.params_encrypted else 0
    try:
        accounts, _ = parameter_cipher.decrypt_accounts(
            module.accounts_encrypted,
            EncryptionContext(
                user_id=encryption_context.user_id,
                module_key=module.key,
                account_index=-1,
            ),
        )
        return len(accounts)
    except ParameterDecryptionError:
        return 0


def schedule_fields(module: Module) -> tuple[str, str, str, str]:
    start = module.start_time or module.default_start_time or "08:00"
    end = module.end_time or module.default_end_time or "10:00"
    cycle = module.repeat_cycle or module.default_repeat_cycle or "daily"
    sub = module.repeat_sub_value
    if cycle in {"weekly", "monthly", "yearly"} and not sub:
        sub = module.default_repeat_sub_value or ""
    if cycle in {"daily", "monthly_15"}:
        sub = ""
    return start, end, cycle, sub or ""


def _migration_statuses(identities: list[tuple[int, str, str | None]]) -> dict[int, str]:
    """Perform one worker handoff per page. Keep the session and ORM objects on the loop."""
    statuses = {}
    for module_id, key, directory in identities:
        if not directory:
            statuses[module_id] = "needs_legacy_key"
        elif directory != key or not (settings.modules_dir / directory).is_dir():
            statuses[module_id] = "directory_mismatch"
        else:
            statuses[module_id] = "ok"
    return statuses


def _module_out(
    module: Module,
    schedule: ModuleSchedule | None,
    encryption_context: EncryptionContext,
    migration_status: str,
    execution_group: tuple[int, str] | None,
) -> ModuleOut:
    start, end, cycle, sub_value = schedule_fields(module)
    account_count = _safe_account_count(module, encryption_context)
    has_params = account_count > 0 if module.multi_account else bool(module.params_encrypted)
    return ModuleOut(
        id=module.id,
        key=module.key,
        directory_name=module.directory_name,
        legacy_key=module.legacy_key,
        physical_directory=(module.directory_name or module.key),
        migration_status=migration_status,
        execution_group_id=execution_group[0] if execution_group else None,
        execution_group_name=execution_group[1] if execution_group else None,
        name=module.name,
        description=module.description,
        author=module.author,
        version=module.version,
        icon=module.icon,
        icon_source=module.icon_source or "url",
        icon_data=module.icon_data,
        start_time=start,
        end_time=end,
        repeat_cycle=cycle,
        repeat_sub_value=sub_value,
        default_start_time=module.default_start_time or "08:00",
        default_end_time=module.default_end_time or "10:00",
        default_repeat_cycle=module.default_repeat_cycle or "daily",
        default_repeat_sub_value=module.default_repeat_sub_value or "",
        enabled=module.enabled,
        push_enabled=bool(module.push_enabled),
        push_independent=bool(module.push_independent),
        push_unified=bool(module.push_unified),
        multi_account=bool(module.multi_account),
        execution_timeout_seconds=(module.execution_timeout_seconds if module.execution_timeout_seconds is not None else 300),
        load_error=module.load_error,
        last_run_at=module.last_run_at,
        last_status=module.last_status,
        last_message=module.last_message,
        current_schedule_at=schedule.scheduled_at if schedule else None,
        schedule_period_start=schedule.period_start if schedule else None,
        schedule_status=schedule.status if schedule else "none",
        schedule_source=schedule.source if schedule else None,
        schedule_fallback_used=bool(schedule.fallback_used) if schedule else False,
        schedule_note=schedule.note if schedule else None,
        has_params=has_params,
        param_count=len(module.param_schema or []),
        account_count=account_count,
        created_at=module.created_at,
        updated_at=module.updated_at,
    )


async def execution_group_info(
    db: AsyncSession, module_ids: list[int] | None = None
) -> dict[int, tuple[int, str]]:
    stmt = (
        select(
            ModuleGroupMember.module_id,
            ModuleGroup.id,
            ModuleGroup.name,
        )
        .join(ModuleGroup, ModuleGroup.id == ModuleGroupMember.group_id)
        .where(ModuleGroup.type == GROUP_TYPE_EXECUTION)
    )
    owners = {}
    statements = [stmt] if module_ids is None else [
        stmt.where(ModuleGroupMember.module_id.in_(ids)) for ids in batched(module_ids, _QUERY_BATCH)
    ]
    for query in statements:
        for module_id, group_id, name in await db.execute(query):
            owners[module_id] = (group_id, name)
    return owners


def _visible_schedule(module: Module, schedule: ModuleSchedule | None) -> ModuleSchedule | None:
    if module.load_error and schedule and schedule.status in {SCHEDULE_PENDING, SCHEDULE_FALLBACK}:
        return None  # Suspended until a successful scan, not an upcoming execution.
    return schedule


async def get_schedule(db: AsyncSession, module: Module) -> ModuleSchedule | None:
    try:
        return _visible_schedule(module, await current_schedule(db, module))
    except Exception:
        logger.exception("读取模块 %s 的随机执行时间失败", module.key)
        return None


async def _catalog_schedules(db: AsyncSession, modules: list[Module]) -> dict[int, ModuleSchedule]:
    now = utcnow()
    keys = [(m.id, period) for m in modules if (period := module_schedule_period(m, now)) is not None]
    schedules: dict[int, ModuleSchedule] = {}
    for batch in batched(keys, _QUERY_BATCH):
        rows = await db.scalars(select(ModuleSchedule).where(
            tuple_(ModuleSchedule.module_id, ModuleSchedule.period_start).in_(batch)
        ))
        schedules.update((row.module_id, row) for row in rows)
    return schedules


async def module_output(
    db: AsyncSession, module: Module, context: EncryptionContext, schedule: ModuleSchedule | None = None,
) -> ModuleOut:
    if schedule is None:
        schedule = await get_schedule(db, module)
    owners = await execution_group_info(db, [module.id])
    statuses = await asyncio.to_thread(_migration_statuses, [(module.id, module.key, module.directory_name)])
    return _module_out(module, schedule, context, statuses[module.id], owners.get(module.id))


async def module_outputs(
    db: AsyncSession, modules: list[Module], *, all_modules: bool = False,
) -> list[ModuleOut]:
    """Use the same public module fields in both group types and the module catalog."""
    if not modules:
        return []
    owner_id = await owner_user_id(db)
    owners = await execution_group_info(db, None if all_modules else [m.id for m in modules])
    schedules = await _catalog_schedules(db, modules)
    identities = [(m.id, m.key, m.directory_name) for m in modules]
    statuses = await asyncio.to_thread(_migration_statuses, identities)
    result = []
    for module in modules:
        context = EncryptionContext(user_id=owner_id, module_key=module.key, account_index=-1)
        schedule = _visible_schedule(module, schedules.get(module.id))
        result.append(_module_out(module, schedule, context, statuses[module.id], owners.get(module.id)))
    return result


@dataclass(frozen=True)
class GroupContents:
    modules: list[Module]
    icon: Module | None
    next_scheduled_at: datetime | None


async def _modules_by_id(db: AsyncSession, ids: set[int]) -> dict[int, Module]:
    result: dict[int, Module] = {}
    for batch in batched(ids, _QUERY_BATCH):
        rows = await db.scalars(select(Module).where(Module.id.in_(batch)))
        result.update((module.id, module) for module in rows)
    return result


def _ordered_members(
    group: ModuleGroup, by_id: dict[int, Module],
) -> list[tuple[ModuleGroupMember, Module]]:
    return [
        (member, by_id[member.module_id])
        for member in sorted(group.members, key=lambda item: (item.position, item.id))
        if member.module_id in by_id
    ]


async def member_modules(
    db: AsyncSession, group: ModuleGroup,
) -> list[tuple[ModuleGroupMember, Module]]:
    by_id = await _modules_by_id(db, {member.module_id for member in group.members})
    return _ordered_members(group, by_id)


async def group_contents(db: AsyncSession, groups: list[ModuleGroup]) -> dict[int, GroupContents]:
    """Reuse selectin-loaded memberships, including shared modules and legacy icons."""
    ids = {member.module_id for group in groups for member in group.members}
    ids.update(g.icon_module_id for g in groups if g.icon_module_id is not None)
    by_id = await _modules_by_id(db, ids)
    next_times: dict[int, datetime] = {}
    for batch in batched((group.id for group in groups), _QUERY_BATCH):
        rows = await db.execute(
            select(ModuleGroupSchedule.group_id, func.min(ModuleGroupSchedule.scheduled_at))
            .where(ModuleGroupSchedule.group_id.in_(batch), ModuleGroupSchedule.status == SCHEDULE_PENDING)
            .group_by(ModuleGroupSchedule.group_id)
        )
        next_times.update({group_id: scheduled_at for group_id, scheduled_at in rows})
    return {
        group.id: GroupContents(
            modules=[module for _, module in _ordered_members(group, by_id)],
            icon=by_id.get(group.icon_module_id) if group.icon_module_id is not None else None,
            next_scheduled_at=next_times.get(group.id),
        )
        for group in groups
    }
