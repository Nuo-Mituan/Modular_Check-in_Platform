"""Persisted global Chrome major version and per-module sync switches."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..contracts import ChromeSyncData
from ..crypto import EncryptionContext, parameter_cipher
from ..models import AppSetting, Module
from ..module_loader import ModuleConfig
from .module_params import (
    ModuleConfigReadError,
    load_module_config,
    validate_module_params_with_config,
)
from .ownership import owner_user_id

logger = logging.getLogger(__name__)
# Ordinary saves, both sync routes and deletion hold this lock from the
# fresh read through commit. PostgreSQL also locks the selected module rows.
chrome_sync_lock = asyncio.Lock()
GLOBAL_KEY = "chrome_major_version"
DEFAULT_CHROME_VERSION = 156
MIN_CHROME_VERSION = 1
MAX_CHROME_VERSION = 999
_SUPPORT_CACHE_MAX = 256
_SUPPORT_CACHE: OrderedDict[tuple[str, object], bool] = OrderedDict()


def _support_cache_key(module: Module) -> tuple[str, object]:
    return module.key, module.updated_at


def _cache_supported(module: Module, supported: bool) -> None:
    key = _support_cache_key(module)
    _SUPPORT_CACHE[key] = supported
    _SUPPORT_CACHE.move_to_end(key)
    while len(_SUPPORT_CACHE) > _SUPPORT_CACHE_MAX:
        _SUPPORT_CACHE.popitem(last=False)


def _cached_supported(module: Module) -> bool | None:
    key = _support_cache_key(module)
    if key not in _SUPPORT_CACHE:
        return None
    _SUPPORT_CACHE.move_to_end(key)
    return _SUPPORT_CACHE[key]


def _sync_key(module_id: int) -> str:
    return f"chrome_sync:{module_id}"


async def delete_module_sync(db: AsyncSession, module_id: int) -> None:
    """Remove the switch in the same transaction as the module."""
    await db.execute(delete(AppSetting).where(AppSetting.key == _sync_key(module_id)))


def invalidate_module_support(module_key: str) -> None:
    """Forget all schema revisions only after the deletion has committed."""
    for cache_key in list(_SUPPORT_CACHE):
        if cache_key[0] == module_key:
            del _SUPPORT_CACHE[cache_key]


class ChromeSyncError(ValueError):
    """Chrome sync could not update the module's persisted parameters."""


class ChromeSyncValidationError(ChromeSyncError):
    """The merged module params failed schema validation."""


class ChromeSyncCorruptError(ChromeSyncError):
    """Persisted module params cannot be decrypted or parsed."""


def valid_chrome_version(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("Chrome 版本必须为整数")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        number = int(value.strip())
    else:
        raise ValueError("Chrome 版本必须为整数")
    if number < MIN_CHROME_VERSION or number > MAX_CHROME_VERSION:
        raise ValueError(f"Chrome 版本必须在 {MIN_CHROME_VERSION}-{MAX_CHROME_VERSION} 之间")
    return number


async def get_global_chrome_version_with_state(db: AsyncSession) -> tuple[int, bool]:
    row = await db.get(AppSetting, GLOBAL_KEY, populate_existing=True)
    if row is None:
        return DEFAULT_CHROME_VERSION, False
    try:
        return valid_chrome_version(row.value), False
    except ValueError as exc:
        logger.warning(
            "全局 Chrome 版本配置损坏 key=%s raw=%r: %s；使用默认值 %s",
            GLOBAL_KEY, row.value, exc, DEFAULT_CHROME_VERSION,
        )
        return DEFAULT_CHROME_VERSION, True


async def get_global_chrome_version(db: AsyncSession) -> int:
    version, _ = await get_global_chrome_version_with_state(db)
    return version


async def _set_setting(db: AsyncSession, key: str, value: str) -> None:
    row = await db.get(AppSetting, key, populate_existing=True)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value


async def _load_config(module: Module, *, persist_schema: bool) -> ModuleConfig:
    try:
        return await load_module_config(module, persist_schema=persist_schema)
    except ModuleConfigReadError as exc:
        raise ChromeSyncCorruptError(str(exc)) from exc


def _supports_config(config: ModuleConfig) -> bool:
    return any(param.key == "chrome_version" for param in config.params)


async def module_supports_chrome(
    module: Module,
    *,
    config: ModuleConfig | None = None,
    persist_schema: bool = False,
) -> bool:
    if module.multi_account:
        return False
    if config is None:
        config = await _load_config(module, persist_schema=persist_schema)
    supported = _supports_config(config)
    _cache_supported(module, supported)
    return supported


async def module_sync_enabled(db: AsyncSession, module_id: int) -> bool:
    row = await db.get(AppSetting, _sync_key(module_id), populate_existing=True)
    return bool(row and row.value == "1")


async def apply_synced_version(
    db: AsyncSession, module_id: int, config: ModuleConfig, params: dict[str, object],
) -> dict[str, object]:
    """A full form may carry an old or missing value for the disabled field."""
    if config.multi_account or not _supports_config(config) or not await module_sync_enabled(db, module_id):
        return params
    return {**params, "chrome_version": await get_global_chrome_version(db)}


async def _write_module_version(
    db: AsyncSession,
    module: Module,
    version: int,
    *,
    user_id: int | None = None,
    config: ModuleConfig | None = None,
) -> bool:
    if config is None:
        config = await _load_config(module, persist_schema=True)
    supported = bool(not module.multi_account and _supports_config(config))
    _cache_supported(module, supported)
    if not supported:
        return False
    context = EncryptionContext(
        user_id=user_id if user_id is not None else await owner_user_id(db),
        module_key=module.key,
        account_index=-1,
    )
    params = {}
    if module.params_encrypted:
        try:
            params = parameter_cipher.decrypt(module.params_encrypted, context)
        except Exception:
            return False
    params["chrome_version"] = version
    try:
        normalized = validate_module_params_with_config(config, params)
    except Exception as exc:
        logger.warning("Chrome 同步参数校验失败 module=%s: %s", module.id, exc)
        raise ChromeSyncValidationError(str(exc)) from exc
    module.params_encrypted = parameter_cipher.encrypt(normalized, context)
    return True


async def _read_module_version_safe(db: AsyncSession, module: Module) -> int | None:
    """Read the stored version without loading config.json (used on disable)."""
    if not module.params_encrypted:
        return None
    try:
        context = EncryptionContext(
            user_id=await owner_user_id(db),
            module_key=module.key,
            account_index=-1,
        )
        raw = parameter_cipher.decrypt(module.params_encrypted, context)
        candidate = raw.get("chrome_version")
        return valid_chrome_version(candidate) if candidate is not None else None
    except Exception:
        logger.warning("读取模块 %s 的 Chrome 版本失败，关闭路径回退 null", module.key, exc_info=True)
        return None


async def set_module_sync(
    db: AsyncSession,
    module: Module,
    enabled: bool,
    *,
    config: ModuleConfig | None = None,
) -> ChromeSyncData:
    if enabled:
        if config is None:
            config = await _load_config(module, persist_schema=True)
        version = await get_global_chrome_version(db)
        if not await _write_module_version(db, module, version, config=config):
            raise ChromeSyncError("无法写入模块 Chrome 版本，请检查模块参数")
        await _set_setting(db, _sync_key(module.id), "1")
        # The session has autoflush disabled. The read below refreshes both
        # existing switches and switches first created by this request.
        await db.flush()
        return await get_module_sync(db, module, config=config)
    # Disabling must not depend on a parseable config.json.
    await _set_setting(db, _sync_key(module.id), "0")
    supported = _cached_supported(module)
    if supported is None:
        try:
            config = await load_module_config(module, persist_schema=False)
        except ModuleConfigReadError:
            supported = any(
                isinstance(item, dict) and item.get("key") == "chrome_version"
                for item in (module.param_schema or [])
            )
        else:
            supported = _supports_config(config)
            _cache_supported(module, supported)
    return ChromeSyncData(
        supported=supported,
        enabled=False,
        chrome_version=await _read_module_version_safe(db, module),
    )


async def get_module_sync(
    db: AsyncSession, module: Module, *, config: ModuleConfig | None = None
) -> ChromeSyncData:
    if config is None:
        config = await _load_config(module, persist_schema=False)
    _cache_supported(module, _supports_config(config))
    context = EncryptionContext(
        user_id=await owner_user_id(db),
        module_key=module.key,
        account_index=-1,
    )
    version: int | None = None
    if module.params_encrypted:
        try:
            raw = parameter_cipher.decrypt(module.params_encrypted, context)
        except Exception as exc:
            logger.error(
                "模块 Chrome 参数解密失败 module=%s", module.key, exc_info=True
            )
            raise ChromeSyncCorruptError("模块参数损坏或无法解密，请重新保存模块配置") from exc
        candidate = raw.get("chrome_version")
        if candidate is not None:
            try:
                version = valid_chrome_version(candidate)
            except ValueError as exc:
                logger.error(
                    "模块 chrome_version 非法 module=%s value=%r", module.key, candidate
                )
                raise ChromeSyncCorruptError("模块 chrome_version 数据损坏，请重新保存模块配置") from exc
    return ChromeSyncData(
        supported=_supports_config(config),
        enabled=await module_sync_enabled(db, module.id),
        chrome_version=version,
    )


async def set_global_chrome_version(db: AsyncSession, value: object) -> tuple[int, int, list[int]]:
    version = valid_chrome_version(value)
    await _set_setting(db, GLOBAL_KEY, str(version))
    # One settings query + one modules query; avoid per-module lookups.
    setting_rows = (
        await db.execute(
            select(AppSetting.key).where(
                AppSetting.key.like("chrome_sync:%"), AppSetting.value == "1"
            )
        )
    ).scalars().all()
    enabled_ids = []
    for key in setting_rows:
        try:
            enabled_ids.append(int(key.split(":", 1)[1]))
        except (IndexError, ValueError):
            continue
    if not enabled_ids:
        return version, 0, []
    modules = (
        await db.execute(
            select(Module).where(Module.id.in_(enabled_ids)).order_by(Module.id)
            .with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().all()
    user_id = await owner_user_id(db)
    changed = 0
    failed: list[int] = []
    for module in modules:
        try:
            wrote = await _write_module_version(db, module, version, user_id=user_id)
        except ChromeSyncCorruptError as exc:
            wrote = False
            logger.warning("全局 Chrome 版本同步参数损坏 module=%s: %s", module.id, exc)
        except ChromeSyncValidationError as exc:
            wrote = False
            logger.warning("全局 Chrome 版本同步参数校验失败 module=%s: %s", module.id, exc)
        if wrote:
            changed += 1
        else:
            failed.append(module.id)
            logger.warning("全局 Chrome 版本同步跳过模块 id=%s（参数不可写）", module.id)
    return version, changed, failed
