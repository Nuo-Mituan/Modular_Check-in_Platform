"""Module management API: CRUD, hot-plug, accounts, random schedule and runs."""

from __future__ import annotations

import hashlib

import asyncio
import concurrent.futures
import json
import logging
import os
import re
# Minimum supported runtime: Python 3.11 (see pyproject requires-python).
import time
from collections import OrderedDict
from contextlib import nullcontext
from functools import partial
from threading import Event, Lock
from weakref import WeakSet
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..crypto import EncryptionContext, ParameterDecryptionError, parameter_cipher
from ..database import SessionLocal, get_db
from ..deps import AuthContext, get_auth_context, get_current_user
from ..models import Module, User
from ..services.remote_url import RemoteUrlError, normalize_remote_url
from ..services.module_remote_icon import RemoteIconError, get_remote_icon
from ..services.module_icon import (
    ModuleIconError,
    load_icon,
)
from ..module_loader import (
    SyncResult,
    get_module_physical_path,
    ModuleConfig,
    ModuleConfigError,
    normalize_accounts,
    parse_config_file,
    sync_modules as scan_module_files,
    validate_and_normalize_params,
    validate_module_key,
)
from ..scheduling import (
    ScheduleError,
    next_occurrence,
    repeat_sub_label,
    validate_schedule,
)
from ..schemas import (
    ChromeSyncOut,
    ChromeSyncUpdate,
    DatabaseUnavailableResponse,
    AccountOut,
    MessageResponse,
    ModuleDetail,
    ModuleOut,
    ModuleUpdateRequest,
    RegenerateScheduleResponse,
    RevealSensitiveRequest,
    RevealSensitiveResponse,
    RunResponse,
    ScanError,
    ScanResponse,
    ScheduleOut,
    SchedulePreviewRequest,
    SchedulePreviewResponse,
    ToggleRequest,
    UploadResponse,
)
from ..security import verify_password
from ..services import execution, module_groups as groups
from ..services.auth_guard import lock_for_user, sensitive_limiter
from ..services.ownership import owner_user_id
from ..services.chrome_sync import (
    ChromeSyncCorruptError,
    ChromeSyncError,
    ChromeSyncValidationError,
    apply_synced_version,
    chrome_sync_lock,
    get_module_sync,
    module_supports_chrome,
    set_module_sync,
)
from ..services.module_deletion import ModuleDeletionError, clean_staged_directory, delete_module_data
from ..services.module_directories import DirectoryConflictError, directory_changes, finish_before_cancel
from ..services.module_installation import InstalledModule, UploadTarget, install_and_sync
from ..services.module_params import ModuleConfigReadError, load_module_config, persist_cipher_upgrade
from ..services.module_update import (
    ModuleUpdateError,
    ModuleUpdateHooks,
    plan_module_update,
)
from ..services.module_query_service import (
    _mask_accounts,
    _mask_params,
    _merge_sensitive_accounts,
    _merge_sensitive_params,
    _sensitive_only,
    get_schedule,
    module_output,
    module_outputs,
    schedule_fields,
)
from ..services.module_upload import ModuleUploadError
from ..services.schedules import (
    commit_module_settings,
    regenerate_current_schedule,
    schedule_to_dict,
)
from ..services.scheduler import scheduler_service
from ..services.push_pool import reconcile_unified_after_module_delete, refresh_after_schedule_change
from ..services.push_state import sync_changed_expectations

logger = logging.getLogger(__name__)

# Scans and uploads must invalidate stale callbacks before their transaction commits.
sync_modules = partial(scan_module_files, before_commit=sync_changed_expectations)

router = APIRouter(
    prefix="/modules",
    tags=["签到模块"],
    dependencies=[Depends(get_current_user)],
)

# Public icon router: browsers load <img> without JS/CSRF and icons are
# non-sensitive, cacheable static resources. Path/traversal checks still apply.
# 此路由故意豁免认证，因为它是 <img> 标签直接加载的静态资源。
# Do NOT merge this route back into the authenticated router.
public_router = APIRouter(prefix="/modules", tags=["签到模块"])


# --------------------------------------------------------------- serializers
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


async def _module_detail(
    db: AsyncSession, module: Module, encryption_context: EncryptionContext
) -> ModuleDetail:
    base = await module_output(db, module, encryption_context)
    schema = list(module.param_schema or [])
    try:
        params = parameter_cipher.decrypt(
            module.params_encrypted, encryption_context
        )
        accounts = _stored_accounts(module, encryption_context)
    except ParameterDecryptionError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"{exc} 可在配置页重新填写并保存参数。",
        ) from exc

    new_params = new_accounts = None
    if module.params_encrypted and not parameter_cipher.is_v2(module.params_encrypted):
        new_params = parameter_cipher.encrypt(params, encryption_context)
    if module.accounts_encrypted:
        try:
            upgraded_accounts, accounts_upgraded = parameter_cipher.decrypt_accounts(
                module.accounts_encrypted, encryption_context
            )
            if accounts_upgraded:
                new_accounts = parameter_cipher.encrypt_accounts(
                    upgraded_accounts, encryption_context
                )
        except ParameterDecryptionError:
            logger.warning(
                "模块 %s 的账号密文升级失败，保留原密文以便后续修复",
                module.key,
                exc_info=True,
            )
    await persist_cipher_upgrade(db, module, params=new_params, accounts=new_accounts)

    return ModuleDetail(
        **base.model_dump(),
        param_schema=schema,
        params={} if module.multi_account else _mask_params(params, schema),
        accounts=[
            AccountOut(**account)
            for account in _mask_accounts(accounts, schema)
        ],
    )


async def _get_module_or_404(
    db: AsyncSession, module_id: int, *, for_update: bool = False, refresh: bool = False,
) -> Module:
    module = await db.get(
        Module, module_id, populate_existing=for_update or refresh, with_for_update=for_update,
    )
    if module is None:
        raise HTTPException(status_code=404, detail="模块不存在")
    return module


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
        raise HTTPException(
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
        raise HTTPException(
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
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _load_modules(db: AsyncSession) -> list[Module]:
    return list((await db.execute(select(Module))).scalars().all())


# ---------------------------------------------------------------------- API
@router.get("", response_model=list[ModuleOut], summary="模块列表")
async def list_modules(db: AsyncSession = Depends(get_db)) -> list[ModuleOut]:
    modules = list(
        (
            await db.execute(
                select(Module).order_by(Module.enabled.desc(), Module.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return await module_outputs(db, modules, all_modules=True)


@router.post(
    "/scan",
    response_model=ScanResponse,
    summary="扫描模块目录并热加载",
    responses={503: {"model": DatabaseUnavailableResponse}},
)
async def scan_modules(db: AsyncSession = Depends(get_db)) -> ScanResponse:
    result = await sync_modules(db)
    if result.session_rebuilt:
        await db.close()
        return await _scan_with_fresh_session(result)

    all_modules = await _load_modules(db)
    await scheduler_service.reconcile(all_modules)
    await refresh_after_schedule_change()
    return _scan_response(result, all_modules)


async def _scan_with_fresh_session(result: SyncResult) -> ScanResponse:
    async with SessionLocal() as fresh_db:
        all_modules = await _load_modules(fresh_db)
        await scheduler_service.reconcile(all_modules)
        await refresh_after_schedule_change()
        return _scan_response(result, all_modules)


def _scan_response(result: SyncResult, all_modules: list[Module]) -> ScanResponse:
    message = (
        f"扫描完成：新增 {result.added} 个，更新 {result.updated} 个，"
        f"异常 {len(result.invalid)} 个"
    )
    return ScanResponse(
        added=result.added,
        updated=result.updated,
        total=len(all_modules),
        invalid=[ScanError(key=key, error=error) for key, error in result.invalid],
        message=message,
    )


@router.post(
    "/upload",
    response_model=UploadResponse,
    summary="上传 ZIP 模块并热安装",
    responses={503: {"model": DatabaseUnavailableResponse}},
)
async def upload_module(
    file: UploadFile = File(..., description="ZIP 压缩包"),
    name: str | None = Form(default=None, description="可选：模块 API 标识，覆盖时沿用原物理目录"),
    overwrite: bool = Query(default=False, description="覆盖同名模块"),
    current_user: User = Depends(get_current_user),
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> UploadResponse:
    try:
        installed = await install_and_sync(
            db, file, name, overwrite, sync=sync_modules,
            user_id=current_user.id, session_id=context.session.id,
        )
        response = await finish_before_cancel(_complete_upload(db, installed))
        if installed.cancelled is not None:
            raise installed.cancelled
        return response
    except DirectoryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ModuleUploadError, ModuleConfigError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        logger.exception("安装上传模块失败")
        raise HTTPException(status_code=500, detail=f"安装模块失败：{exc}") from exc
    finally:
        await finish_before_cancel(file.close())


async def _complete_upload(db: AsyncSession, installed: InstalledModule) -> UploadResponse:
    target, result = installed.target, installed.result
    args = (target.key, result, target.directory, target.identity)
    try:
        if result.session_rebuilt:
            await db.close()
            return await _upload_with_fresh_session(*args)
        return await _finish_upload(db, *args)
    except (ModuleUploadError, DirectoryConflictError):
        raise
    except Exception:
        logger.exception("模块已提交，使用新会话重试调度和结果读取：%s", target.key)
        await db.close()
        return await _upload_with_fresh_session(*args)


async def _upload_with_fresh_session(
    key: str,
    sync_result: SyncResult,
    directory: str,
    identity: tuple[int, datetime] | None,
) -> UploadResponse:
    async with SessionLocal() as fresh_db:
        return await _finish_upload(fresh_db, key, sync_result, directory, identity)


async def _finish_upload(
    db: AsyncSession,
    key: str,
    sync_result: SyncResult,
    directory: str,
    identity: tuple[int, datetime] | None,
) -> UploadResponse:
    module = await db.scalar(
        select(Module).where(Module.key == key).execution_options(populate_existing=True)
    )
    UploadTarget(key, directory, identity).validate(sync_result, module)
    assert module is not None
    all_modules = await _load_modules(db)
    await scheduler_service.reconcile(all_modules)
    await refresh_after_schedule_change()
    encryption_context = EncryptionContext(
        user_id=await owner_user_id(db), module_key=module.key, account_index=-1
    )
    message = f"模块「{module.name}」安装成功，已加入模块列表"
    if not module.enabled:
        message += "（默认禁用，请配置账号与随机时间后启用）"
    return UploadResponse(
        message=message,
        module=await module_output(db, module, encryption_context),
    )


@router.post(
    "/schedule-preview",
    response_model=SchedulePreviewResponse,
    include_in_schema=False,
)
@router.post(
    "/schedule/preview",
    response_model=SchedulePreviewResponse,
    summary="预览周期子选项与下一次执行日期",
)
async def preview_schedule(payload: SchedulePreviewRequest) -> SchedulePreviewResponse:
    try:
        start, end, cycle, sub_value = validate_schedule(
            payload.start_time,
            payload.end_time,
            payload.repeat_cycle,
            payload.repeat_sub_value,
        )
    except ScheduleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    today = datetime.now(settings.timezone_info).date()
    try:
        occurrence = next_occurrence(cycle, today, sub_value)
    except ScheduleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return SchedulePreviewResponse(
        start_time=start,
        end_time=end,
        repeat_cycle=cycle,
        repeat_sub_value=sub_value,
        label=repeat_sub_label(cycle, sub_value),
        next_occurrence=occurrence,
    )


_ICON_RATE: dict[str, list[float]] = {}
_ICON_RATE_WINDOW = 60.0
_ICON_RATE_CLEANUP = 120.0
_ICON_RATE_LIMIT = 120
_ICON_RATE_LAST_CLEANUP = 0.0
_ICON_DECODE_LOCK = asyncio.Lock()
def _safe_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except (ValueError, TypeError):
        logger.warning(
            "环境变量 %s=%r 非法，使用默认值 %s", name, raw, default
        )
        return default


def _safe_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (ValueError, TypeError):
        logger.warning(
            "环境变量 %s=%r 非法，使用默认值 %s", name, raw, default
        )
        return default


# Icon decode configuration is loaded lazily on first icon request so that
# importing this module never validates environment variables. Supported vars:
# ICON_DECODE_POOL_SIZE (4), ICON_DECODE_POOL_MAX (16),
# ICON_DECODE_TIMEOUT (10.0). Runtime changes require a service restart.
# TODO: support hot reload through an explicit settings endpoint.
_ICON_CONFIG_DEFAULTS: dict[str, float] = {
    "ICON_DECODE_POOL_SIZE": 4,
    "ICON_DECODE_POOL_MAX": 16,
    "ICON_DECODE_TIMEOUT": 10.0,
}
_ICON_DECODE_POOL_SIZE = int(_ICON_CONFIG_DEFAULTS["ICON_DECODE_POOL_SIZE"])
_ICON_DECODE_POOL_MAX = int(_ICON_CONFIG_DEFAULTS["ICON_DECODE_POOL_MAX"])
_ICON_DECODE_TIMEOUT = float(_ICON_CONFIG_DEFAULTS["ICON_DECODE_TIMEOUT"])
_ICON_CONFIG_INITIALIZED = False
_ICON_CONFIG_LOCK = Lock()
_ACTIVE_ICON_EVENTS: "WeakSet[Event]" = WeakSet()
_ICON_DECODE_POOL: concurrent.futures.ThreadPoolExecutor | None = None


def _load_icon_config() -> None:
    """Load icon pool env vars once, on first request.

    Environment changes after the first call do not take effect; restart the
    service to apply new values.
    """
    global _ICON_DECODE_POOL_SIZE, _ICON_DECODE_POOL_MAX
    global _ICON_DECODE_TIMEOUT, _ICON_CONFIG_INITIALIZED, _ICON_DECODE_POOL
    if _ICON_CONFIG_INITIALIZED:
        return
    with _ICON_CONFIG_LOCK:
        if _ICON_CONFIG_INITIALIZED:
            return
        size = _safe_int_env(
            "ICON_DECODE_POOL_SIZE",
            int(_ICON_CONFIG_DEFAULTS["ICON_DECODE_POOL_SIZE"]),
        )
        maximum = _safe_int_env(
            "ICON_DECODE_POOL_MAX",
            int(_ICON_CONFIG_DEFAULTS["ICON_DECODE_POOL_MAX"]),
        )
        timeout = _safe_float_env(
            "ICON_DECODE_TIMEOUT",
            _ICON_CONFIG_DEFAULTS["ICON_DECODE_TIMEOUT"],
        )
        new_size = max(1, min(size, maximum))
        if _ICON_DECODE_POOL is None:
            _ICON_DECODE_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=new_size
            )
        _ICON_DECODE_POOL_SIZE = new_size
        _ICON_DECODE_POOL_MAX = maximum
        _ICON_DECODE_TIMEOUT = timeout
        _ICON_CONFIG_INITIALIZED = True


def _get_icon_decode_pool() -> concurrent.futures.ThreadPoolExecutor:
    _load_icon_config()
    if _ICON_DECODE_POOL is None:
        raise RuntimeError("图标解码线程池未初始化")
    return _ICON_DECODE_POOL


def _tracked_load_icon(candidate: Path) -> tuple[bytes, str, int]:
    """Run a decode while publishing a completion event for shutdown.

    Event allocation is cheap relative to icon decoding and is bounded by
    concurrent decode requests; no object pooling is needed at this volume.
    """
    event = Event()
    _ACTIVE_ICON_EVENTS.add(event)
    try:
        return load_icon(candidate)
    finally:
        event.set()
        _ACTIVE_ICON_EVENTS.discard(event)


def shutdown_icon_decode_pool() -> None:
    """Stop accepting work and wait for tracked decode events.

    Events are set exclusively by worker threads in _tracked_load_icon;
    shutdown only waits and logs. Timed-out tasks are not forcefully
    terminated because Python ThreadPoolExecutor does not support interruption.
    """
    if _ICON_DECODE_POOL is None:
        return
    try:
        pool = _ICON_DECODE_POOL
        pool.shutdown(wait=False, cancel_futures=True)
        events = list(_ACTIVE_ICON_EVENTS)
        if not events:
            logger.warning("图标解码线程池关闭时没有活动任务")
        for event in events:
            completed = event.wait(timeout=5)
            if not completed:
                logger.warning(
                    "图标解码任务未在5秒内完成，线程可能仍在运行"
                )
        _ACTIVE_ICON_EVENTS.clear()
    except Exception:
        logger.warning("图标解码线程池关闭失败", exc_info=True)


_ICON_CACHE: "OrderedDict[tuple[str, int], tuple[bytes, str, float]]" = OrderedDict()
_ICON_CACHE_TTL = 60.0
_ICON_CACHE_MAX = 128
_ICON_CACHE_LOCK = Lock()


def _cleanup_icon_rate(now: float) -> None:
    global _ICON_RATE_LAST_CLEANUP
    if now - _ICON_RATE_LAST_CLEANUP < 60:
        return
    cutoff = now - _ICON_RATE_CLEANUP
    stale_ips = [
        ip for ip, stamps in list(_ICON_RATE.items())
        if not stamps or stamps[-1] < cutoff
    ]
    for ip in stale_ips:
        _ICON_RATE.pop(ip, None)
    _ICON_RATE_LAST_CLEANUP = now


def _cache_get(cache_key: tuple[str, int]) -> tuple[bytes, str] | None:
    with _ICON_CACHE_LOCK:
        cached = _ICON_CACHE.get(cache_key)
        if cached is None:
            return None
        if time.monotonic() - cached[2] >= _ICON_CACHE_TTL:
            _ICON_CACHE.pop(cache_key, None)
            return None
        _ICON_CACHE.move_to_end(cache_key)
        return cached[0], cached[1]


def _cache_put(cache_key: tuple[str, int], data: bytes, media_type: str) -> None:
    with _ICON_CACHE_LOCK:
        _ICON_CACHE[cache_key] = (data, media_type, time.monotonic())
        _ICON_CACHE.move_to_end(cache_key)
        while len(_ICON_CACHE) > _ICON_CACHE_MAX:
            _ICON_CACHE.popitem(last=False)


def _icon_response(
    request: Request, data: bytes, media_type: str, mtime_ns: int
) -> Response:
    etag = f'"{mtime_ns}-{hashlib.sha256(data).hexdigest()[:16]}"'
    headers = {
        "Cache-Control": "public, max-age=86400, must-revalidate",
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=media_type, headers=headers)


def _icon_rate_allowed(client_ip: str) -> bool:
    now = time.monotonic()
    _cleanup_icon_rate(now)
    bucket = [
        stamp for stamp in _ICON_RATE.get(client_ip, [])
        if now - stamp < _ICON_RATE_WINDOW
    ]
    if len(bucket) >= _ICON_RATE_LIMIT:
        return False
    bucket.append(now)
    _ICON_RATE[client_ip] = bucket
    return True


async def _resolve_icon_candidate(
    db: AsyncSession, key: str, path: str
) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", key):
        raise HTTPException(status_code=400, detail="模块标识不合法")
    module = await db.scalar(select(Module).where(Module.key == key))
    directory = module.directory_name if module and module.directory_name else key
    try:
        validate_module_key(directory)
    except ModuleConfigError as exc:
        logger.warning("模块图标目录映射非法：key=%s directory=%r", key, directory)
        raise HTTPException(status_code=403, detail="模块标识不合法") from exc
    if "\x00" in path or "\\" in path or path.startswith("/"):
        raise HTTPException(status_code=400, detail="图标路径不合法")
    from pathlib import PurePosixPath

    rel = PurePosixPath(path)
    if rel.is_absolute() or any(part in {"..", ""} for part in rel.parts):
        raise HTTPException(status_code=400, detail="图标路径不合法")
    module_root = (settings.modules_dir / directory).resolve()
    root = settings.modules_dir.resolve()
    if not module_root.is_relative_to(root):
        logger.warning("模块图标目录越界：key=%s directory=%s", key, directory)
        raise HTTPException(status_code=403, detail="图标路径不合法")
    candidate = (module_root / rel).resolve()
    if not candidate.is_relative_to(module_root):
        logger.warning("拒绝模块图标路径越界：%s/%s", key, path)
        raise HTTPException(status_code=403, detail="图标路径不合法")
    return candidate


@public_router.get("/icon", summary="读取签到模块本地图标")
async def module_icon(
    request: Request,
    key: str = Query(min_length=1, max_length=80),
    path: str = Query(default="icon.ico", min_length=1, max_length=255),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Serve a module-local icon; directory_name comes from Module metadata."""
    client_ip = request.client.host if request.client else "unknown"
    if not _icon_rate_allowed(client_ip):
        return Response(
            content=json.dumps({"detail": "图标请求过于频繁"}).encode(),
            status_code=429,
            media_type="application/json",
            headers={"Retry-After": "60"},
        )
    candidate = await _resolve_icon_candidate(db, key, path)

    try:
        current_mtime = await asyncio.to_thread(
            lambda: candidate.stat().st_mtime_ns
        )
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="图标不存在") from None
    cache_key = (str(candidate.resolve()), current_mtime)
    cached = _cache_get(cache_key)
    if cached is not None:
        data, media_type = cached
        return _icon_response(request, data, media_type, current_mtime)

    pool = _get_icon_decode_pool()
    try:
        async with _ICON_DECODE_LOCK:
            cached = _cache_get(cache_key)
            if cached is not None:
                data, media_type = cached
            else:
                loop = asyncio.get_running_loop()
                data, media_type, mtime_ns = await asyncio.wait_for(
                    loop.run_in_executor(pool, _tracked_load_icon, candidate),
                    timeout=_ICON_DECODE_TIMEOUT,
                )
                cache_key = (str(candidate.resolve()), mtime_ns)
                _cache_put(cache_key, data, media_type)
    except asyncio.TimeoutError:
        return Response(
            content=json.dumps({"detail": "图标解码超时"}).encode(),
            status_code=504,
            media_type="application/json",
            headers={"Retry-After": "1"},
        )
    except ModuleIconError as exc:
        logger.warning(
            "模块图标读取失败：key=%s path=%s resolved=%s detail=%s",
            key, path, candidate, exc.detail,
        )
        content = {"detail": exc.detail}
        if exc.code is not None:
            content["code"] = exc.code
        return JSONResponse(
            status_code=exc.status_code,
            content=content,
            headers={"Cache-Control": "no-store"},
        )
    return _icon_response(request, data, media_type, current_mtime)

@router.get("/{module_id}/icon", summary="代理远程模块图标")
async def module_remote_icon(
    module_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    module = await _get_module_or_404(db, module_id)
    icon = str(module.icon or "")
    if not icon.startswith(("http://", "https://")):
        raise HTTPException(status_code=404, detail="图标不存在")
    try:
        data, content_type, digest = await get_remote_icon(module.id, icon)
    except RemoteIconError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    etag = f'"{digest}"'
    headers = {"Cache-Control": "public, max-age=86400, immutable", "ETag": etag, "X-Content-Type-Options": "nosniff"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=content_type, headers=headers)


@router.get("/{module_id}", response_model=ModuleDetail, summary="模块详情、账号与执行时间")
async def get_module(module_id: int, db: AsyncSession = Depends(get_db)) -> ModuleDetail:
    module = await _get_module_or_404(db, module_id)
    context = EncryptionContext(
        user_id=await owner_user_id(db), module_key=module.key, account_index=-1
    )
    return await _module_detail(db, module, context)


@router.post(
    "/{module_id}/reveal-sensitive",
    response_model=RevealSensitiveResponse,
    summary="二次密码校验后显示敏感参数明文",
)
async def reveal_sensitive(
    module_id: int,
    payload: RevealSensitiveRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RevealSensitiveResponse:
    user_id = current_user.id
    lock = lock_for_user(user_id)
    async with lock:
        wait = sensitive_limiter.retry_after(user_id)
        if wait > 0:
            raise HTTPException(
                status_code=429,
                detail="尝试次数过多，请稍后再试",
                headers={"Retry-After": str(wait)},
            )
        # Drop the request's read snapshot before verifying and reloading, so a
        # concurrent password change cannot make us accept a stale hash.
        await db.rollback()
        stored_user = await db.get(User, user_id)
        module = await db.get(Module, module_id)
        if stored_user is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        if module is None:
            raise HTTPException(status_code=404, detail="模块不存在")
        if not await asyncio.to_thread(
            verify_password, payload.current_password, stored_user.password_hash
        ):
            sensitive_limiter.record_failure(user_id)
            raise HTTPException(status_code=400, detail="当前密码不正确")
        sensitive_limiter.reset(user_id)

        context = EncryptionContext(
            user_id=await owner_user_id(db),
            module_key=module.key,
            account_index=-1,
        )
        schema = list(module.param_schema or [])
        try:
            params = parameter_cipher.decrypt(module.params_encrypted, context)
            accounts = _stored_accounts(module, context)
        except ParameterDecryptionError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"{exc} 可在配置页重新填写并保存参数。",
            ) from exc
        sensitive_params = _sensitive_only(cast("dict[str, Any]", params), schema)
        sensitive_accounts = [
            AccountOut(
                id=account.get("id", ""),
                label=account.get("label", ""),
                params=_sensitive_only(cast("dict[str, Any]", account.get("params") or {}), schema),
            )
            for account in accounts
        ]
        return RevealSensitiveResponse(
            params={} if module.multi_account else sensitive_params,
            accounts=sensitive_accounts,
        )


@router.get(
    "/{module_id}/chrome-sync",
    response_model=ChromeSyncOut,
    responses={409: {"description": "模块参数损坏或无法解密"}},
    summary="读取模块 Chrome 同步状态",
)
async def get_chrome_sync(module_id: int, db: AsyncSession = Depends(get_db)) -> ChromeSyncOut:
    try:
        # This read also populates the support cache. It must not restore an
        # obsolete entry after the deletion transaction invalidated the key.
        async with chrome_sync_lock:
            module = await _get_module_or_404(db, module_id, refresh=True)
            config = await load_module_config(module, persist_schema=False)
            data = await get_module_sync(db, module, config=config)
    except ModuleConfigReadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ChromeSyncCorruptError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ChromeSyncOut(**data)


@router.put(
    "/{module_id}/chrome-sync",
    response_model=ChromeSyncOut,
    responses={409: {"description": "模块参数损坏或无法解密"}},
    summary="设置模块 Chrome 同步开关",
)
async def update_chrome_sync(
    module_id: int, payload: ChromeSyncUpdate, db: AsyncSession = Depends(get_db)
) -> ChromeSyncOut:
    try:
        async with chrome_sync_lock:
            module = await _get_module_or_404(db, module_id, for_update=True)
            config = None
            if payload.enabled:
                config = await load_module_config(module, persist_schema=True)
                if not await module_supports_chrome(module, config=config):
                    raise HTTPException(status_code=400, detail="该模块不支持自定义 Chrome 版本")
            data = await set_module_sync(db, module, payload.enabled, config=config)
            await db.commit()
    except ModuleConfigReadError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ChromeSyncValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ChromeSyncError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ChromeSyncOut(**data)


@router.put("/{module_id}", response_model=ModuleDetail, summary="保存账号、随机时间与推送开关")
async def update_module(
    module_id: int,
    payload: ModuleUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> ModuleDetail:
    async with chrome_sync_lock:
        module = await _get_module_or_404(db, module_id, for_update=True)
        identity = execution.ModuleIdentity.of(module)
        context = await _save_module_config(db, module, payload)

    if module.enabled:
        await scheduler_service.refresh_module(module_id)
    else:
        scheduler_service.unschedule_module(module_id)
    await refresh_after_schedule_change()
    module = await _get_module_or_404(db, module_id, refresh=True)
    if execution.ModuleIdentity.of(module) != identity:
        raise HTTPException(status_code=409, detail="模块已变更，请刷新后再操作")
    return await _module_detail(db, module, context)


async def _save_module_config(
    db: AsyncSession, module: Module, payload: ModuleUpdateRequest,
) -> EncryptionContext:
    config = await _live_config(module, require_entry=payload.enabled is True)
    if isinstance(config.icon, str) and config.icon.startswith(("http://", "https://")):
        try:
            normalize_remote_url(config.icon, field_label="模块图标")
        except RemoteUrlError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    context = EncryptionContext(
        user_id=await owner_user_id(db), module_key=module.key, account_index=-1
    )
    if payload.params is not None:
        params = await apply_synced_version(db, module.id, config, payload.params)
        payload = payload.model_copy(update={"params": params})
    hooks = ModuleUpdateHooks(
        schedule_fields=schedule_fields,
        stored_accounts=_stored_accounts,
        merge_accounts=_merge_sensitive_accounts,
        validate_accounts=_validated_accounts,
        stored_params=_stored_params,
        merge_params=_merge_sensitive_params,
        validate_params=validate_and_normalize_params,
        validate_stored_params=_validated_stored_params,
    )
    try:
        plan = plan_module_update(module, payload, config, context, hooks)
    except ModuleUpdateError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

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
    return context


@router.patch("/{module_id}/enabled", response_model=ModuleOut, summary="启用或禁用模块")
async def toggle_module(
    module_id: int,
    payload: ToggleRequest,
    db: AsyncSession = Depends(get_db),
) -> ModuleOut:
    module = await _get_module_or_404(db, module_id, for_update=True)
    context = EncryptionContext(
        user_id=await owner_user_id(db), module_key=module.key, account_index=-1
    )
    if payload.enabled:
        config = await _live_config(module, require_entry=True)
        if module.load_error:
            raise HTTPException(
                status_code=400,
                detail=f"模块加载异常，无法启用：{module.load_error}",
            )
        if config.multi_account:
            if not _validated_accounts(module, config, context):
                raise HTTPException(status_code=400, detail="请至少添加一个账号")
        else:
            _validated_stored_params(module, config, context)
        module.multi_account = bool(config.multi_account)
    module.enabled = payload.enabled
    await commit_module_settings(db, module)
    await db.refresh(module)
    if module.enabled:
        await scheduler_service.refresh_module(module.id)
    else:
        scheduler_service.unschedule_module(module.id)
    await refresh_after_schedule_change()
    await db.refresh(module)
    return await module_output(db, module, context)


@router.post(
    "/{module_id}/schedule/regenerate",
    response_model=RegenerateScheduleResponse,
    summary="手动重新生成本期随机时间",
)
async def regenerate_schedule(
    module_id: int, db: AsyncSession = Depends(get_db)
) -> RegenerateScheduleResponse:
    module = await _get_module_or_404(db, module_id)
    context = EncryptionContext(
        user_id=await owner_user_id(db), module_key=module.key, account_index=-1
    )
    expected = execution.ModuleIdentity.of(module)
    try:
        async with execution.module_operation_guard(module_id, busy_message="模块正在执行，请稍后再生成"):
            current = await _get_module_or_404(db, module_id, refresh=True)
            if execution.ModuleIdentity.of(current) != expected:
                raise ScheduleError("模块已变更，请刷新后再生成")
            schedule = await regenerate_current_schedule(module_id)
            await scheduler_service.refresh_module(module_id)
    except (ScheduleError, execution.ExecutionBusyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await refresh_after_schedule_change()
    await db.refresh(module)
    schedule = await get_schedule(db, module) or schedule
    return RegenerateScheduleResponse(
        message="本期随机执行时间已重新生成",
        schedule=ScheduleOut.model_validate(schedule_to_dict(schedule)),
        module=await module_output(db, module, context, schedule),
    )


@router.post("/{module_id}/run", response_model=RunResponse, summary="立即执行一次")
async def run_module_now(
    module_id: int, db: AsyncSession = Depends(get_db)
) -> RunResponse:
    module = await _get_module_or_404(db, module_id)
    try:
        log_id = await execution.launch_manual_execution(
            module_id, expected=execution.ModuleIdentity.of(module),
        )
    except execution.ExecutionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except execution.ExecutionRejectedError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except execution.ExecutionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RunResponse(log_id=log_id)


@router.post("/{module_id}/test", response_model=RunResponse, summary="开发者模式下执行一次测试")
async def test_module_now(
    module_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RunResponse:
    module = await _get_module_or_404(db, module_id)
    try:
        log_id = await execution.launch_test_execution(
            module_id, current_user.id, expected=execution.ModuleIdentity.of(module),
        )
    except execution.DeveloperModeDisabledError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except execution.ExecutionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except execution.ExecutionRejectedError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except execution.ExecutionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RunResponse(log_id=log_id, message="测试执行已触发，请查看执行日志")


@router.delete("/{module_id}", response_model=MessageResponse, summary="彻底删除模块")
async def delete_module(
    module_id: str,
    delete_files: bool = Query(default=True, description="同时删除模块目录"),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    """Hard-delete a module, its physical directory and dependent rows."""
    if module_id.isdigit():
        module = await db.get(Module, int(module_id))
    else:
        module = await db.scalar(select(Module).where(Module.key == module_id))
    if module is None:
        raise HTTPException(status_code=404, detail="模块不存在")
    target_id = module.id
    identity = execution.ModuleIdentity.of(module)
    group_id = await groups.execution_group_for_module(db, target_id)
    guard = groups.group_operation_guard(group_id) if group_id is not None else nullcontext()
    try:
        async with guard, execution.module_deletion_guard(target_id):
            async with chrome_sync_lock, directory_changes.mutation():
                current = await _get_module_or_404(db, target_id, for_update=True)
                if execution.ModuleIdentity.of(current) != identity:
                    raise HTTPException(status_code=409, detail="模块已变更，请刷新后再删除")
                if await groups.execution_group_for_module(db, target_id) != group_id:
                    raise HTTPException(status_code=409, detail="执行分组已变更，请刷新后再删除")
                name = current.name
                result = await delete_module_data(db, current, delete_files=delete_files)
                scheduler_service.unschedule_module(target_id)
    except DirectoryConflictError as exc:
        raise HTTPException(
            status_code=409, detail=f"{exc}，如仅删除当前记录，请指定 delete_files=false",
        ) from exc
    except (groups.GroupExecutionBusyError, execution.ExecutionBusyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ModuleConfigError as exc:
        raise HTTPException(status_code=403, detail="模块目录路径不合法") from exc
    except ModuleDeletionError as exc:
        logger.exception("模块硬删除失败：key=%s", identity.key)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    cleaned = await clean_staged_directory(result.trash_path)
    remaining = await _load_modules(db)
    await scheduler_service.reconcile(remaining)
    await reconcile_unified_after_module_delete()
    if result.cancelled is not None:
        raise result.cancelled
    message = f"模块「{name}」已彻底删除"
    if not cleaned:
        message += "；数据库记录已删除，但临时目录需手动清理，请查看服务日志"
    return MessageResponse(message=message)
