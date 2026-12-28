"""Module group management (normal and serial execution groups)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..deps import get_current_user
from ..models import GROUP_TYPE_EXECUTION, ModuleGroup
from ..schemas import (
    GroupModuleAdd,
    GroupReorder,
    GroupRunOut,
    ModuleGroupCreate,
    ModuleGroupDetail,
    ModuleGroupOut,
    ModuleGroupUpdate,
)
from ..services import module_groups as groups
from ..services.push_pool import reconcile_group_after_update
from ..services.module_query_service import group_contents, module_outputs
from ..services.scheduler import scheduler_service
from ..scheduling import ScheduleError

router = APIRouter(
    prefix="/groups",
    tags=["模块分组"],
    dependencies=[Depends(get_current_user)],
)


def _error(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


async def _detail(db: AsyncSession, group_id: int) -> ModuleGroupDetail:
    group, active = await groups.group_with_progress(db, group_id)
    progress = GroupRunOut.model_validate(active) if active is not None else None
    contents = (await group_contents(db, [group]))[group.id]
    summary = groups.summarize_group(group, contents)
    output = await module_outputs(db, contents.modules)
    return ModuleGroupDetail(**summary, modules=output, active_run=progress)


@router.get("", response_model=list[ModuleGroupOut], summary="分组列表")
async def list_groups(db: AsyncSession = Depends(get_db)) -> list[ModuleGroupOut]:
    return [ModuleGroupOut(**item) for item in await groups.list_groups(db)]


@router.post("", response_model=ModuleGroupDetail, summary="创建分组")
async def create_group(
    payload: ModuleGroupCreate, db: AsyncSession = Depends(get_db)
) -> ModuleGroupDetail:
    try:
        group = await groups.create_group(
            db,
            name=payload.name,
            description=payload.description,
            type=payload.type,
            execute_time=payload.execute_time,
            start_time=payload.start_time,
            end_time=payload.end_time,
            repeat_cycle=payload.repeat_cycle,
            repeat_sub_value=payload.repeat_sub_value,
            push_unified=payload.push_unified,
            push_independent=payload.push_independent,
        )
    except ValueError as exc:
        raise _error(exc) from exc
    if group.type == GROUP_TYPE_EXECUTION:
        await scheduler_service.refresh_group(group.id)
        await reconcile_group_after_update(group.id)
    return await _detail(db, group.id)


@router.get("/{group_id}", response_model=ModuleGroupDetail, summary="分组详情")
async def get_group(group_id: int, db: AsyncSession = Depends(get_db)) -> ModuleGroupDetail:
    return await _detail(db, group_id)


@router.put("/{group_id}", response_model=ModuleGroupDetail, summary="更新分组")
async def update_group(
    group_id: int,
    payload: ModuleGroupUpdate,
    db: AsyncSession = Depends(get_db),
) -> ModuleGroupDetail:
    try:
        async with groups.group_operation_guard(group_id):
            await groups.update_group(
                db,
                group_id,
                name=payload.name,
                description=payload.description,
                icon_module_id=payload.icon_module_id,
                clear_icon=payload.clear_icon,
                execute_time=payload.execute_time,
                start_time=payload.start_time,
                end_time=payload.end_time,
                repeat_cycle=payload.repeat_cycle,
                repeat_sub_value=payload.repeat_sub_value,
                push_unified=payload.push_unified,
                push_independent=payload.push_independent,
            )
            group = await groups.get_group(db, group_id)
            if group.type == GROUP_TYPE_EXECUTION:
                await scheduler_service.refresh_group(group_id)
                await reconcile_group_after_update(group_id)
    except groups.GroupExecutionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise _error(exc) from exc
    return await _detail(db, group_id)


@router.delete("/{group_id}", summary="删除分组")
async def delete_group(group_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, object]:
    try:
        resume_ids = await groups.delete_group(db, group_id)
    except groups.GroupExecutionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    scheduler_service.unschedule_group(group_id)
    for module_id in resume_ids:
        await scheduler_service.refresh_module(module_id)
    await reconcile_group_after_update(group_id)
    return {"ok": True}


@router.post("/{group_id}/modules", response_model=ModuleGroupDetail, summary="添加模块到分组")
async def add_group_module(
    group_id: int,
    payload: GroupModuleAdd,
    db: AsyncSession = Depends(get_db),
) -> ModuleGroupDetail:
    try:
        group = await groups.add_module(db, group_id, payload.module_id)
    except groups.GroupExecutionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise _error(exc) from exc
    if group.type == GROUP_TYPE_EXECUTION:
        scheduler_service.unschedule_module(payload.module_id, include_retry=False)
        await scheduler_service.refresh_group(group_id)
        await reconcile_group_after_update(group_id)
    return await _detail(db, group_id)


@router.delete("/{group_id}/modules/{module_id}", response_model=ModuleGroupDetail, summary="从分组移除模块")
async def remove_group_module(
    group_id: int,
    module_id: int,
    db: AsyncSession = Depends(get_db),
) -> ModuleGroupDetail:
    try:
        group = await groups.remove_module(db, group_id, module_id)
    except groups.GroupExecutionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if group.type == GROUP_TYPE_EXECUTION:
        await scheduler_service.refresh_module(module_id)
        await scheduler_service.refresh_group(group_id)
        await reconcile_group_after_update(group_id)
    return await _detail(db, group_id)


@router.put("/{group_id}/order", response_model=ModuleGroupDetail, summary="调整分组内模块顺序")
async def reorder_group_modules(
    group_id: int,
    payload: GroupReorder,
    db: AsyncSession = Depends(get_db),
) -> ModuleGroupDetail:
    try:
        async with groups.group_operation_guard(group_id):
            await groups.reorder_modules(db, group_id, payload.module_ids)
    except groups.GroupExecutionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise _error(exc) from exc
    return await _detail(db, group_id)


@router.post(
    "/{group_id}/schedule/regenerate",
    summary="重新生成执行分组本期随机时间",
)
async def regenerate_group_schedule(
    group_id: int, db: AsyncSession = Depends(get_db)
) -> dict[str, object]:
    await groups.get_group(db, group_id)
    try:
        schedule = await groups.regenerate_and_refresh_group_schedule(group_id)
    except ScheduleError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await reconcile_group_after_update(group_id)
    return {
        "message": "本期执行时间已重新生成",
        "scheduled_at": schedule.scheduled_at,
    }


@router.get("/{group_id}/run", response_model=GroupRunOut, summary="查询分组后台执行进度")
async def get_group_run(
    group_id: int, run_id: str, response: Response, db: AsyncSession = Depends(get_db),
) -> GroupRunOut:
    group = await db.get(ModuleGroup, group_id)
    run = groups.group_run(group, run_id) if group is not None else None
    if run is None:
        raise HTTPException(status_code=404, detail="分组执行记录不存在或已过期")
    response.headers["Cache-Control"] = "no-store"
    return GroupRunOut.model_validate(run)


@router.post(
    "/{group_id}/run", summary="立即执行执行分组", response_model=dict[str, object],
    responses={202: {"model": GroupRunOut, "description": "已启动或复用后台执行任务"}},
)
async def run_group(
    group_id: int, response: Response, db: AsyncSession = Depends(get_db), *, background: bool = False,
) -> dict[str, object]:
    group = await groups.get_group(db, group_id)
    if group.type != GROUP_TYPE_EXECUTION:
        raise HTTPException(status_code=400, detail="只有执行分组可以立即执行")
    try:
        if background:
            run = await groups.start_group_run(group)
            response.status_code = 202
            return GroupRunOut.model_validate(run).model_dump()
        await db.close()  # The legacy synchronous call may wait for many minutes.
        result = await groups.execute_execution_group(
            group_id, notify=False, scheduled=False
        )
    except groups.GroupExecutionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, **result}
