"""Validate, merge and commit module settings for both PUT and PATCH."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from ..crypto import EncryptionContext, ParameterDecryptionError, parameter_cipher
from ..models import Module
from ..module_loader import (
    ModuleConfig, ModuleConfigError, get_module_physical_path, normalize_accounts,
    parse_config_file, validate_and_normalize_params,
)
from ..schemas import ModuleUpdateRequest, ToggleRequest
from ..scheduling import ScheduleError, validate_schedule
from .chrome_sync import apply_synced_version
from .module_query_service import _merge_sensitive_accounts, _merge_sensitive_params, schedule_fields
from .ownership import owner_user_id
from .remote_url import RemoteUrlError, normalize_remote_url
from .schedules import commit_module_settings


def _stored_accounts(
    module: Module, encryption_context: EncryptionContext
) -> list[dict[str, object]]:
    """Expose multi-account data, with a legacy single-account fallback."""
    if not module.multi_account:
        return []
    if module.accounts_encrypted:
        accounts, _ = parameter_cipher.decrypt_accounts(
            module.accounts_encrypted,
            EncryptionContext(
                user_id=encryption_context.user_id,
                module_key=module.key,
                account_index=-1,
            ),
        )
        return accounts
    if module.params_encrypted:
        params = parameter_cipher.decrypt(
            module.params_encrypted, encryption_context
        )
        return [
            {
                "id": f"legacy-{module.id}",
                "label": "",
                "params": params,
            }
        ]
    return []


def _read_live_config(module: Module, require_entry: bool) -> ModuleConfig:
    path = get_module_physical_path(module)
    config = parse_config_file(path / "config.json")
    if require_entry and not module.load_error and not (path / "main.py").is_file():
        raise ModuleConfigError("缺少 main.py")
    return config


async def _live_config(module: Module, *, require_entry: bool = False) -> ModuleConfig:
    try:
        return await asyncio.to_thread(_read_live_config, module, require_entry)
    except ModuleConfigError as exc:
        raise ModuleUpdateError(
            status_code=409,
            detail=f"模块配置文件不可用：{exc}。请修复后点击“扫描目录”。",
        ) from exc


def _stored_params(
    module: Module, encryption_context: EncryptionContext
) -> dict[str, object]:
    try:
        return parameter_cipher.decrypt(
            module.params_encrypted, encryption_context
        )
    except ParameterDecryptionError as exc:
        raise ModuleUpdateError(
            status_code=409,
            detail=f"{exc} 在配置页重新填写参数后保存即可恢复。",
        ) from exc


def _validated_stored_params(
    module: Module,
    config: ModuleConfig,
    encryption_context: EncryptionContext,
) -> dict[str, object]:
    try:
        return validate_and_normalize_params(
            config, _stored_params(module, encryption_context)
        )
    except ModuleConfigError as exc:
        raise ModuleUpdateError(status_code=400, detail=str(exc)) from exc


def _validated_accounts(
    module: Module,
    config: ModuleConfig,
    encryption_context: EncryptionContext,
    accounts: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    raw = (
        _stored_accounts(module, encryption_context)
        if accounts is None
        else accounts
    )
    try:
        return normalize_accounts(config, raw)
    except ModuleConfigError as exc:
        raise ModuleUpdateError(status_code=400, detail=str(exc)) from exc


@dataclass
class ModuleUpdatePlan:
    start_time: str
    end_time: str
    repeat_cycle: str
    repeat_sub_value: str
    schedule_changed: bool
    target_enabled: bool
    params_encrypted: str | None = None
    accounts_encrypted: str | None = None
    validated_params: dict[str, object] | None = None
    validated_accounts: list[dict[str, object]] | None = None
    execution_timeout_seconds: int = 300


class ModuleUpdateError(ValueError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _next_schedule(module: Module, payload: ModuleUpdateRequest) -> tuple[str, str, str, str, bool]:
    current = schedule_fields(module)
    start = payload.start_time if payload.start_time is not None else current[0]
    end = payload.end_time if payload.end_time is not None else current[1]
    cycle = payload.repeat_cycle if payload.repeat_cycle is not None else current[2]
    if payload.repeat_sub_value is not None:
        sub = payload.repeat_sub_value
    elif cycle != current[2]:
        sub = ""
    else:
        sub = current[3]
    try:
        next_values = validate_schedule(start, end, cycle, sub)
    except ScheduleError as exc:
        raise ModuleUpdateError(400, str(exc)) from exc
    return (*next_values, next_values != current)


def _apply_accounts(
    module: Module,
    payload: ModuleUpdateRequest,
    config: ModuleConfig,
    context: EncryptionContext,
) -> tuple[str | None, list[dict[str, object]] | None]:
    if payload.params is not None:
        raise ModuleUpdateError(400, "该模块启用了多账号模式，请使用 accounts 字段提交账号列表")
    if payload.accounts is None:
        return None, None
    incoming = [account.model_dump() for account in payload.accounts]
    stored = _stored_accounts(module, context)
    merged = _merge_sensitive_accounts(incoming, stored, list(module.param_schema or []))
    validated = _validated_accounts(module, config, context, merged)
    return parameter_cipher.encrypt_accounts(validated, context), validated


def _apply_params(
    module: Module,
    payload: ModuleUpdateRequest,
    config: ModuleConfig,
    context: EncryptionContext,
) -> tuple[str | None, dict[str, object] | None]:
    if payload.accounts is not None:
        raise ModuleUpdateError(400, "该模块未启用多账号模式，请使用 params 字段")
    if payload.params is None:
        return None, None
    stored = (
        _stored_params(module, context) if module.params_encrypted else {}
    )
    merged = _merge_sensitive_params(payload.params, stored, list(module.param_schema or []))
    try:
        normalized = validate_and_normalize_params(config, merged)
    except ModuleConfigError as exc:
        raise ModuleUpdateError(400, str(exc)) from exc
    return parameter_cipher.encrypt(normalized, context), normalized


def _validate_enabled(
    module: Module, config: ModuleConfig, context: EncryptionContext,
    accounts: list[dict[str, object]] | None = None,
    params: dict[str, object] | None = None, *, toggle: bool = False,
) -> None:
    if module.load_error:
        reason = "无法启用" if toggle else "暂时无法启用"
        raise ModuleUpdateError(400, f"模块加载异常，{reason}：{module.load_error}")
    if config.multi_account:
        if accounts is None:
            accounts = _validated_accounts(module, config, context)
        if not accounts:
            raise ModuleUpdateError(400, "请至少添加一个账号")
    elif params is None:
        _validated_stored_params(module, config, context)


def plan_module_update(
    module: Module,
    payload: ModuleUpdateRequest,
    config: ModuleConfig,
    context: EncryptionContext,
) -> ModuleUpdatePlan:
    start, end, cycle, sub, changed = _next_schedule(module, payload)
    target_enabled = module.enabled if payload.enabled is None else payload.enabled
    fields_set = payload.model_fields_set
    if "execution_timeout_seconds" in fields_set:
        execution_timeout = payload.execution_timeout_seconds
    else:
        execution_timeout = module.execution_timeout_seconds
    if execution_timeout is None:
        execution_timeout = 300
    accounts_encrypted = None
    params_encrypted = None
    validated_params = None
    validated_accounts = None
    if config.multi_account:
        accounts_encrypted, validated_accounts = _apply_accounts(
            module, payload, config, context
        )
    else:
        params_encrypted, validated_params = _apply_params(
            module, payload, config, context
        )
    if target_enabled:
        _validate_enabled(module, config, context, validated_accounts, validated_params)
    return ModuleUpdatePlan(
        start_time=start,
        end_time=end,
        repeat_cycle=cycle,
        repeat_sub_value=sub,
        schedule_changed=changed,
        target_enabled=target_enabled,
        params_encrypted=params_encrypted,
        accounts_encrypted=accounts_encrypted,
        validated_params=validated_params,
        validated_accounts=validated_accounts,
        execution_timeout_seconds=execution_timeout,
    )


async def save_module_settings(
    db: AsyncSession, module: Module, payload: ModuleUpdateRequest | ToggleRequest,
) -> EncryptionContext:
    context = EncryptionContext(
        user_id=await owner_user_id(db), module_key=module.key, account_index=-1
    )
    try:
        if isinstance(payload, ToggleRequest):
            if payload.enabled:
                config = await _live_config(module, require_entry=True)
                _validate_enabled(module, config, context, toggle=True)
                module.multi_account = bool(config.multi_account)
            module.enabled = payload.enabled
            await commit_module_settings(db, module)
        else:
            await _apply_config(db, module, payload, context)
    except ParameterDecryptionError as exc:
        raise ModuleUpdateError(409, f"{exc} 在配置页重新填写参数后保存即可恢复。") from exc
    return context


async def _apply_config(
    db: AsyncSession, module: Module, payload: ModuleUpdateRequest, context: EncryptionContext,
) -> None:
    config = await _live_config(module, require_entry=payload.enabled is True)
    if isinstance(config.icon, str) and config.icon.startswith(("http://", "https://")):
        try:
            normalize_remote_url(config.icon, field_label="模块图标")
        except RemoteUrlError as exc:
            raise ModuleUpdateError(status_code=400, detail=str(exc)) from exc
    if payload.params is not None:
        params = await apply_synced_version(db, module.id, config, payload.params)
        payload = payload.model_copy(update={"params": params})
    plan = plan_module_update(module, payload, config, context)
    module.start_time = plan.start_time
    module.end_time = plan.end_time
    module.repeat_cycle = plan.repeat_cycle
    module.repeat_sub_value = plan.repeat_sub_value
    module.multi_account = bool(config.multi_account)
    module.execution_timeout_seconds = plan.execution_timeout_seconds
    if plan.params_encrypted is not None:
        module.params_encrypted = plan.params_encrypted
    if plan.accounts_encrypted is not None:
        module.accounts_encrypted = plan.accounts_encrypted
    if payload.push_independent is not None or payload.push_unified is not None:
        if payload.push_independent is not None:
            module.push_independent = payload.push_independent
        if payload.push_unified is not None:
            module.push_unified = payload.push_unified
        module.push_enabled = bool(module.push_independent or module.push_unified)
    elif payload.push_enabled is not None:
        module.push_independent = payload.push_enabled
        module.push_unified = False
        module.push_enabled = payload.push_enabled
    module.enabled = plan.target_enabled
    await commit_module_settings(db, module, schedule_changed=plan.schedule_changed)
