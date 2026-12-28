"""Public health check and authenticated system metadata."""

from __future__ import annotations

import asyncio
import os
import subprocess
from functools import lru_cache
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from ..config import settings
from sqlalchemy.ext.asyncio import AsyncSession
from ..database import SessionLocal, get_db
from ..deps import get_current_user
from ..schemas import (
    HealthOut,
    LogSettingsOut,
    LogSettingsUpdate,
    LogSettingsUpdateOut,
    DeveloperModeOut,
    DeveloperModeUpdate,
    MetaOut,
    RuntimeMetricsOut,
    SystemLogOut,
    SystemLogPage,
    VersionInfoOut,
    ChromeSettingsOut,
    ChromeSettingsUpdate,
    ChromeSettingsUpdateOut,
)
from ..scheduling import CYCLE_LABELS, REPEAT_CYCLES
from ..services.maintenance import purge_old_logs
from ..services.ring_log import ring_log
from ..services.push_outbox import pending_count as outbox_pending_count
from ..services.auth_sessions import invalidate_all_sessions
from ..services.preferences import set_developer_mode
from ..services.chrome_sync import chrome_sync_lock, get_global_chrome_version_with_state, set_global_chrome_version
from ..services.version_check import get_latest_release, newer_version
from ..services.hub import hub
from ..services.scheduler import scheduler_service
from ..timeutils import utcnow

health_router = APIRouter(tags=["系统"])


@health_router.get("/health", response_model=HealthOut, summary="健康检查")
async def health() -> HealthOut:
    return HealthOut(
        status="ok",
        app=settings.app_name,
        version=settings.app_version,
        scheduler_running=scheduler_service.running,
        time=utcnow(),
    )


meta_router = APIRouter(
    prefix="/meta",
    tags=["系统"],
    dependencies=[Depends(get_current_user)],
)


@lru_cache(maxsize=1)
def _resolve_git_commit() -> str:
    configured = os.environ.get("GIT_COMMIT", "").strip()
    if configured:
        return configured
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], text=True, timeout=2
        ).strip() or "unknown"
    except Exception:
        return "unknown"


@health_router.get("/version", response_model=VersionInfoOut, summary="版本与更新判定信息")
async def version_info(request: Request, response: Response) -> VersionInfoOut:
    now = datetime.now(timezone.utc).isoformat()
    release = await get_latest_release()
    has_update = bool(release and newer_version(release.tag_name, settings.app_version))
    etag = f'"v{settings.app_version}-{release.tag_name if release else "none"}-{int(has_update)}"'
    response.headers["Cache-Control"] = "no-store"
    response.headers["ETag"] = etag
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=dict(response.headers))
    return VersionInfoOut(
        version=settings.app_version,
        build_time=os.environ.get("BUILD_TIME", now),
        git_commit=await asyncio.to_thread(_resolve_git_commit),
        min_supported_client=os.environ.get("MIN_SUPPORTED_CLIENT", "1.0.0"),
        recommended=True,
        release_notes_url=f"/Releases/v{settings.app_version}/RELEASE_NOTES.md",
        payload_checksum=os.environ.get("PAYLOAD_CHECKSUM") or None,
        payload_bytes=int(os.environ["PAYLOAD_BYTES"]) if os.environ.get("PAYLOAD_BYTES") else None,
        environment=os.environ.get("APP_ENV", "production"),
        latest_version=release.tag_name if release else None,
        has_update=has_update,
        html_url=release.html_url if release else None,
        check_failed=release is None,
    )


@meta_router.get("", response_model=MetaOut, summary="系统信息")
async def meta() -> MetaOut:
    return MetaOut(
        app_name=settings.app_name,
        version=settings.app_version,
        timezone=settings.timezone,
        module_timeout=settings.module_timeout,
        account_interval_min_seconds=settings.account_interval_min_seconds,
        account_interval_max_seconds=settings.account_interval_max_seconds,
        upload_max_mb=settings.upload_max_mb,
        log_retention_days=ring_log.get_retention_days(),
        repeat_cycles=[
            {"value": cycle, "label": CYCLE_LABELS[cycle]}
            for cycle in REPEAT_CYCLES
        ],
        modules_dir=str(settings.modules_dir),
    )


settings_router = APIRouter(
    prefix="/settings",
    tags=["系统"],
    dependencies=[Depends(get_current_user)],
)


async def _log_settings() -> LogSettingsOut:
    stats = await ring_log.stats_async()
    return LogSettingsOut(
        retention_days=ring_log.get_retention_days(),
        total_rows=int(stats.get("total_rows", 0)),  # type: ignore[call-overload]  # TODO(v1.0.3): fix typing
        total_bytes=int(stats.get("total_bytes", 0)),  # type: ignore[call-overload]  # TODO(v1.0.3): fix typing
    )


@settings_router.get("/chrome", response_model=ChromeSettingsOut, summary="读取全局 Chrome 版本")
async def get_chrome_settings(db: AsyncSession = Depends(get_db)) -> ChromeSettingsOut:
    version, degraded = await get_global_chrome_version_with_state(db)
    return ChromeSettingsOut(chrome_major_version=version, degraded=degraded)


@settings_router.put(
    "/chrome",
    response_model=ChromeSettingsUpdateOut,
    responses={207: {"model": ChromeSettingsUpdateOut, "description": "部分模块同步失败"}},
    summary="保存全局 Chrome 版本",
)
async def update_chrome_settings(
    payload: ChromeSettingsUpdate, response: Response, db: AsyncSession = Depends(get_db)
) -> ChromeSettingsUpdateOut:
    try:
        async with chrome_sync_lock:
            version, changed, failed = await set_global_chrome_version(db, payload.chrome_major_version)
            await db.commit()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if failed:
        response.status_code = 207
    return ChromeSettingsUpdateOut(
        chrome_major_version=version,
        synced_count=changed,
        expected_count=changed + len(failed),
        failed_module_ids=failed,
    )


@settings_router.get("/logs", response_model=LogSettingsOut, summary="读取日志保留设置")
async def get_log_settings() -> LogSettingsOut:
    return await _log_settings()


@settings_router.get(
    "/developer", response_model=DeveloperModeOut, summary="读取开发者模式"
)
async def get_developer_mode(
    current_user=Depends(get_current_user),
) -> DeveloperModeOut:
    return DeveloperModeOut(enabled=bool(current_user.developer_mode_enabled))


@settings_router.put(
    "/developer", response_model=DeveloperModeOut, summary="开启或关闭开发者模式"
)
async def update_developer_mode(
    payload: DeveloperModeUpdate,
    current_user=Depends(get_current_user),
) -> DeveloperModeOut:
    async with SessionLocal() as db:
        updated = await set_developer_mode(db, current_user.id, payload.enabled)
        if updated:
            await invalidate_all_sessions(db, current_user.id)
            await db.commit()
    if not updated:
        raise HTTPException(status_code=404, detail="用户不存在")
    return DeveloperModeOut(enabled=payload.enabled)


@settings_router.put(
    "/logs", response_model=LogSettingsUpdateOut, summary="修改日志保留天数并立即裁剪"
)
async def update_log_settings(payload: LogSettingsUpdate) -> LogSettingsUpdateOut:
    removed_ring = await asyncio.to_thread(
        ring_log.set_retention_days, payload.retention_days
    )
    removed_history, removed_files = await purge_old_logs(payload.retention_days)
    current = await _log_settings()
    return LogSettingsUpdateOut(
        **current.model_dump(),
        removed_ring=removed_ring,
        removed_history=removed_history,
        removed_files=removed_files,
        message=(
            f"已保存 {payload.retention_days} 天保留策略，"
            f"清理环形日志 {removed_ring} 条、历史记录 {removed_history} 条、"
            f"旧文件 {removed_files} 个"
        ),
    )



system_router = APIRouter(
    prefix="/system",
    tags=["系统"],
    dependencies=[Depends(get_current_user)],
)


@system_router.get(
    "/logs", response_model=SystemLogPage, summary="只读系统/应用日志"
)
async def system_logs(
    scope_type: str | None = None,
    level: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> SystemLogPage:
    page = max(1, page)
    page_size = max(1, min(100, page_size))
    rows, total = await ring_log.read_page_async(
        page=page,
        page_size=page_size,
        scope_type=scope_type,
        level=level,
    )
    return SystemLogPage(
        items=[SystemLogOut(**row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=max(1, (total + page_size - 1) // page_size) if total else 0,
    )


@system_router.get(
    "/metrics", response_model=RuntimeMetricsOut, summary="只读运行时指标"
)
async def runtime_metrics() -> RuntimeMetricsOut:
    from ..main import get_db_log_rate_limiter_snapshot
    from ..module_loader import (
        get_pool_metrics_snapshot,
        get_stripe_contention_stats,
    )

    pool_metrics, stripe_contention = await asyncio.gather(
        asyncio.to_thread(get_pool_metrics_snapshot),
        asyncio.to_thread(get_stripe_contention_stats),
    )

    return RuntimeMetricsOut(
        ring=await ring_log.stats_async(),
        sse=hub.metrics(),
        push_outbox_pending=await outbox_pending_count(),
        db_log_rate_limiter=get_db_log_rate_limiter_snapshot(),
        pool_metrics=pool_metrics,
        stripe_contention=stripe_contention,
    )
