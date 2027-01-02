"""Dynamic random-schedule integration with APScheduler.

Each enabled module has up to three one-shot DateTrigger jobs:

* ``module:<id>:plan``     -> local midnight on the next cycle start
* ``module:<id>:exec``     -> the generated random execution moment
* ``module:<id>:fallback`` -> window midpoint, only acts if no schedule exists

A separate ``module:<id>:retry`` job resumes a persisted network timeout retry.

Execution groups follow the same pattern, with a group plan job at local 00:05
on the next execution day (``group:<id>:plan``) and one execution job
(``group:<id>:exec``).

A global hourly safety job retries missing current-period generation, and a
daily maintenance job prunes old logs.  There are no per-module CronTriggers.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select

from apscheduler.executors.base import BaseExecutor, run_coroutine_job, run_job
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.util import iscoroutinefunction_partial

from ..config import settings
from ..database import SessionLocal
from ..models import GROUP_TYPE_EXECUTION, Module, ModuleGroup, ModuleRetry
from ..scheduling import (
    GROUP_PLAN_TIME,
    ScheduleError,
    midpoint_scheduled_at,
    needs_advance_plan,
    next_plan_at,
    next_occurrence,
    period_start_for,
    repeat_sub_label,
    occurrence_expired,
    validate_schedule,
)
from .execution import run_scheduled
from .maintenance import purge_old_logs
from .push import notify_module
from .push_delivery import recover_pending_supplements
from .push_pool import configure_daily_batch, flush_due_batches
from .schedules import (
    SCHEDULE_CANCELLED,
    SCHEDULE_EXECUTED,
    SCHEDULE_FALLBACK,
    SCHEDULE_MISFIRE_GRACE_SECONDS,
    SCHEDULE_MISSED,
    SCHEDULE_PENDING,
    ScheduleIdentity,
    apply_fallback,
    ensure_current_schedule,
    ensure_group_schedule,
    group_plan_lock,
    mark_schedule_finished,
    claim_schedule_for_execution,
)

logger = logging.getLogger(__name__)

MODULE_JOB_PREFIX = "module:"
GROUP_JOB_PREFIX = "group:"
MAINTENANCE_JOB_ID = "system:log-retention"
RETRY_JOB_ID = "system:schedule-retry"
UNIFIED_SWEEP_JOB_ID = "system:unified-batch-sweep"
UNIFIED_SWEEP_MAX_IDLE = timedelta(minutes=5)


class _JobExecutor(BaseExecutor):
    """Track submitted jobs using APScheduler's executor extension points."""

    def __init__(self) -> None:
        super().__init__()
        self._inflight: set[asyncio.Future[Any]] = set()
        self._logger_name = "apscheduler.executors.default"

    def start(self, scheduler, alias) -> None:
        super().start(scheduler, alias)
        self._logger_name = f"apscheduler.executors.{alias}"

    def _do_submit_job(self, job, run_times) -> None:
        loop = asyncio.get_running_loop()
        # This application registers all jobs in APScheduler's default job store.
        jobstore_alias = "default"
        future: asyncio.Future[Any]
        if iscoroutinefunction_partial(job.func):
            future = loop.create_task(
                run_coroutine_job(job, jobstore_alias, run_times, self._logger_name)
            )
        else:
            future = loop.run_in_executor(
                None, run_job, job, jobstore_alias, run_times, self._logger_name
            )
        self._inflight.add(future)

        def completed(task: asyncio.Future[Any]) -> None:
            self._inflight.discard(task)
            try:
                events = task.result()
            except BaseException as exc:
                self._run_job_error(job.id, exc, exc.__traceback__)
            else:
                self._run_job_success(job.id, events)

        future.add_done_callback(completed)

    def pending(self) -> tuple[asyncio.Future[Any], ...]:
        return tuple(self._inflight)

    def shutdown(self, wait: bool = True) -> None:
        for future in self.pending():
            if not future.done():
                future.cancel()


class SchedulerService:
    """APScheduler facade.

    Execution-time log dedupe is process-local: the same module/day/schedule
    logs once while this process lives; a restart may log it once again.
    """

    def __init__(self) -> None:
        self._scheduler: AsyncIOScheduler | None = None
        self._executor: _JobExecutor | None = None
        self._unified_plan_lock = asyncio.Lock()
        self._unified_sweep_lock = asyncio.Lock()
        self._unified_plan_pending = False
        # Only in-flight refreshes have a token. Unscheduling invalidates a
        # pending result before it can re-register any of the three jobs.
        self._module_refreshes: dict[int, object] = {}
        self._retry_reads: dict[object, set[int]] = {}
        # Per-process only; intentionally not persisted to the business DB.
        self._schedule_log_keys: dict[int, tuple[object, datetime]] = {}

    @property
    def scheduler(self) -> AsyncIOScheduler | None:
        return self._scheduler

    @property
    def running(self) -> bool:
        return bool(self._scheduler and self._scheduler.running)

    def start(self, *, paused: bool = False) -> None:
        if self._scheduler is not None:
            return
        executor = _JobExecutor()
        scheduler = AsyncIOScheduler(
            executors={"default": executor},
            timezone=settings.timezone_info,
            job_defaults={
                "coalesce": True,
                "max_instances": 1,
                "misfire_grace_time": 300,
            },
        )
        scheduler.start(paused=paused)
        self._executor = executor
        self._scheduler = scheduler
        self._scheduler.add_job(
            self._cleanup_logs,
            trigger=CronTrigger(hour=3, minute=10, timezone=settings.timezone_info),
            id=MAINTENANCE_JOB_ID,
            name="清理过期执行日志",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self._ensure_unified_batch,
            trigger=CronTrigger(hour=0, minute=5, timezone=settings.timezone_info),
            id="system:unified-batch-init",
            name="初始化统一推送批次",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self._plan_unified_batch,
            trigger=CronTrigger(hour=1, minute=0, timezone=settings.timezone_info),
            id="system:unified-batch-plan",
            name="计算统一推送时间",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        self._scheduler.add_job(
            self._sweep_unified_batches,
            trigger=DateTrigger(run_date=datetime.now(timezone.utc) + timedelta(seconds=1)),
            id=UNIFIED_SWEEP_JOB_ID,
            name="统一推送主触发与超时兜底检查",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )
        self._scheduler.add_job(
            recover_pending_supplements,
            trigger=IntervalTrigger(minutes=5),
            id="system:supplement-recovery",
            name="补发推送 PENDING 审计补偿",
            replace_existing=True,
            max_instances=1,
        )
        self._scheduler.add_job(
            self._hourly_retry,
            trigger=CronTrigger(minute=0, timezone=settings.timezone_info),
            id=RETRY_JOB_ID,
            name="整点随机时间生成补偿",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )
        logger.info("调度器已启动，时区=%s（随机时间调度）", settings.timezone)

    def shutdown(self) -> tuple[asyncio.Future[Any], ...]:
        self._module_refreshes.clear()
        pending: tuple[asyncio.Future[Any], ...] = ()
        if self._scheduler is not None and self._scheduler.running:
            # APScheduler 3's AsyncIOExecutor cancels and clears the futures
            # synchronously when its queued shutdown runs. Pause dispatch and
            # keep our own snapshot to await cancellation in the lifespan.
            self._scheduler.pause()
            if self._executor is not None:
                pending = tuple(self._executor.pending())
            self._scheduler.shutdown(wait=False)
            logger.info("调度器已停止")
        self._scheduler = None
        self._executor = None
        return pending

    # ------------------------------------------------------------------ ids
    def _plan_id(self, module_id: int) -> str:
        return f"{MODULE_JOB_PREFIX}{module_id}:plan"

    def _exec_id(self, module_id: int) -> str:
        return f"{MODULE_JOB_PREFIX}{module_id}:exec"

    def _fallback_id(self, module_id: int) -> str:
        return f"{MODULE_JOB_PREFIX}{module_id}:fallback"

    def _module_job_ids(self, module_id: int) -> tuple[str, str, str]:
        return (
            self._plan_id(module_id),
            self._exec_id(module_id),
            self._fallback_id(module_id),
        )

    def unschedule_module(self, module_id: int, *, include_retry: bool = True) -> None:
        self._module_refreshes.pop(module_id, None)
        if include_retry:
            self._invalidate_retry_reads(module_id)
        if self._scheduler is None:
            return
        ids = self._module_job_ids(module_id)
        for job_id in (*ids, self._retry_id(module_id)) if include_retry else ids:
            if self._scheduler.get_job(job_id) is not None:
                try:
                    self._scheduler.remove_job(job_id)
                except Exception:
                    logger.debug("移除调度任务失败：%s", job_id, exc_info=True)

    def _retry_id(self, module_id: int) -> str:
        return f"{MODULE_JOB_PREFIX}{module_id}:retry"

    def schedule_retry(
        self, module_id: int, due: datetime, *, not_before: datetime | None = None,
    ) -> None:
        if self._scheduler is None or not self._scheduler.running:
            return
        earliest = not_before or datetime.now(timezone.utc) + timedelta(seconds=1)
        self._scheduler.add_job(
            self._run_timeout_retry,
            trigger=DateTrigger(run_date=max(due, earliest)),
            args=[module_id],
            id=self._retry_id(module_id),
            name=f"模块 {module_id} 超时重试",
            replace_existing=True,
            misfire_grace_time=None,
        )

    def unschedule_retry(self, module_id: int) -> None:
        self._invalidate_retry_reads(module_id)
        if self._scheduler is None:
            return
        job_id = self._retry_id(module_id)
        if self._scheduler.get_job(job_id) is not None:
            self._scheduler.remove_job(job_id)

    def _invalidate_retry_reads(self, module_id: int) -> None:
        for invalidated in self._retry_reads.values():
            invalidated.add(module_id)

    async def _runnable_retries(self, module_id: int | None = None) -> list[tuple[int, datetime]]:
        """Keep a delayed database read from reinstating a withdrawn retry."""
        query = (
            select(ModuleRetry.module_id, ModuleRetry.retry_at)
            .join(Module, Module.id == ModuleRetry.module_id)
            .where(
                ModuleRetry.retry_at.is_not(None),
                Module.enabled.is_(True),
                Module.load_error.is_(None),
            )
        )
        if module_id is not None:
            query = query.where(ModuleRetry.module_id == module_id)
        token = object()
        invalidated: set[int] = set()
        self._retry_reads[token] = invalidated
        try:
            async with SessionLocal() as db:
                rows = (await db.execute(query)).all()
            return [(mid, due) for mid, due in rows if mid not in invalidated and due is not None]
        finally:
            del self._retry_reads[token]

    async def recover_retries(self) -> None:
        """Restore one-shot jobs from the DB after startup or scheduler errors."""
        if not self.running:
            return
        for module_id, due in await self._runnable_retries():
            if self._scheduler and self._scheduler.get_job(self._retry_id(module_id)) is None:
                self.schedule_retry(module_id, due)

    async def _run_timeout_retry(self, module_id: int) -> int | None:
        log_id = None
        try:
            log_id = await run_scheduled(module_id, timeout_retry=True)
        except Exception:
            logger.exception("模块 %s 超时重试失败", module_id)
        if self.running:
            for _, due in await self._runnable_retries(module_id):
                # If a test or group holds the execution lock, check again shortly.
                earliest = datetime.now(timezone.utc) + timedelta(minutes=1) if log_id is None else None
                self.schedule_retry(module_id, due, not_before=earliest)
        return log_id

    def _add_job(self, func, trigger, job_id: str, name: str) -> None:
        if self._scheduler is None:
            return
        self._scheduler.add_job(
            func,
            trigger=trigger,
            id=job_id,
            name=name,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )

    # -------------------------------------------------------------- planning
    async def _load_module(self, module_id: int) -> Module | None:
        async with SessionLocal() as db:
            return await db.get(Module, module_id)

    async def _next_unified_sweep_at(self) -> datetime:
        """Return the next meaningful push activity, bounded by a safety idle."""
        from .push_state import BATCH_PENDING, fallback_finished, sweep_candidates

        now = datetime.now(timezone.utc)
        local_now = now.astimezone(settings.timezone_info)
        candidates: list[datetime] = []
        async with SessionLocal() as db:
            batches = await sweep_candidates(db, local_now.date().isoformat(), now)
        for batch in batches:
            if fallback_finished(batch):
                continue
            values = (
                (batch.trigger_at, batch.timeout_at)
                if batch.status == BATCH_PENDING
                else (batch.timeout_at,)
            )
            for value in values:
                if value is None:
                    continue
                value = value.astimezone(timezone.utc)
                if value <= now:
                    # Already-due work retries at most once a minute.
                    candidates.append(now + timedelta(seconds=60))
                else:
                    candidates.append(value)
        next_midnight = datetime.combine(
            local_now.date() + timedelta(days=1),
            time(0, 0, 5),
            tzinfo=settings.timezone_info,
        ).astimezone(timezone.utc)
        candidates.append(next_midnight)
        due = min(candidates)
        return min(due, now + UNIFIED_SWEEP_MAX_IDLE)

    async def refresh_unified_sweep(self, *, strict: bool = False) -> None:
        """Keep a safety wakeup on failure, reporting failed planning to foreground callers."""
        async with self._unified_sweep_lock:
            if self._scheduler is None or not self._scheduler.running:
                return
            try:
                run_at = await self._next_unified_sweep_at()
            except Exception:
                self._install_sweep(datetime.now(timezone.utc) + UNIFIED_SWEEP_MAX_IDLE)
                if strict:
                    raise
                logger.exception("计算下一次统一推送检查时间失败，使用安全间隔")
                return
            self._install_sweep(run_at)

    def _install_sweep(self, run_at: datetime) -> None:
        if self._scheduler is None or not self._scheduler.running:
            return
        self._scheduler.add_job(
            self._sweep_unified_batches,
            trigger=DateTrigger(run_date=run_at),
            id=UNIFIED_SWEEP_JOB_ID,
            name="统一推送主触发与超时兜底检查",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )

    async def _load_validated_module(
        self, module_id: int
    ) -> tuple[Module, str, str, str, str] | None:
        module = await self._load_module(module_id)
        if module is None or not module.enabled or module.load_error:
            return None
        try:
            start_time, end_time, cycle, sub_value = validate_schedule(
                module.start_time,
                module.end_time,
                module.repeat_cycle,
                module.repeat_sub_value,
            )
        except ScheduleError as exc:
            logger.warning("模块 %s 随机时间配置无效：%s", module.key, exc)
            return None
        return module, start_time, end_time, cycle, sub_value

    def _schedule_plan_job(self, module: Module, cycle: str, sub_value: str) -> None:
        now = datetime.now(timezone.utc)
        plan_at = next_plan_at(cycle, settings.timezone_info, now, sub_value)
        try:
            self._add_job(
                self._make_plan_job(module.id),
                DateTrigger(run_date=plan_at),
                self._plan_id(module.id),
                f"{module.name} 执行日生成随机时间",
            )
        except Exception:
            logger.exception("模块 %s 注册周期计划任务失败", module.key)

    def _schedule_execution_job(
        self, module: Module, schedule, start_time: str, end_time: str,
        cycle: str, sub_value: str, now: datetime,
    ) -> None:
        if (
            schedule is None
            or schedule.status not in {SCHEDULE_PENDING, SCHEDULE_FALLBACK}
            or not schedule.scheduled_at
            or occurrence_expired(schedule.period_start, schedule.scheduled_at, now, settings.timezone_info)
        ):
            return
        try:
            plan = ScheduleIdentity.of(schedule)
            if plan.owner_id != module.id:
                return
            self._add_job(
                self._make_execution_job(plan),
                DateTrigger(run_date=plan.scheduled_at),
                self._exec_id(module.id),
                f"{module.name} 随机执行",
            )
            marker = (
                schedule.scheduled_at.astimezone(settings.timezone_info).date(),
                schedule.scheduled_at.astimezone(timezone.utc),
            )
            if self._schedule_log_keys.get(module.id) != marker:
                self._schedule_log_keys[module.id] = marker
                logger.info(
                    "模块 %s 已安排本次执行：%s（%s，%s-%s）",
                    module.key,
                    schedule.scheduled_at.astimezone(settings.timezone_info).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    repeat_sub_label(cycle, sub_value),
                    start_time,
                    end_time,
                )
        except Exception:
            logger.exception("模块 %s 注册执行任务失败", module.key)

    def _schedule_fallback_job(
        self, module: Module, schedule, start_time: str, end_time: str,
        cycle: str, sub_value: str, today: date, now: datetime,
    ) -> None:
        if today != period_start_for(cycle, today, sub_value):
            return
        midpoint = midpoint_scheduled_at(
            period_start_for(cycle, today, sub_value),
            start_time,
            end_time,
            settings.timezone_info,
        )
        needs_watchdog = schedule is None or schedule.status == SCHEDULE_CANCELLED
        if not needs_watchdog or midpoint <= now:
            return
        try:
            self._add_job(
                self._make_fallback_job(module.id),
                DateTrigger(run_date=midpoint),
                self._fallback_id(module.id),
                f"{module.name} 随机时间兜底检查",
            )
        except Exception:
            logger.exception("模块 %s 注册兜底任务失败", module.key)

    async def refresh_module(self, module_id: int) -> bool:
        """Recompute module plan/execution/fallback jobs."""
        self.unschedule_module(module_id, include_retry=False)
        token = object()
        self._module_refreshes[module_id] = token
        try:
            return await self._refresh_module(module_id, token)
        finally:
            if self._module_refreshes.get(module_id) is token:
                del self._module_refreshes[module_id]

    async def _refresh_module(self, module_id: int, token: object) -> bool:
        from .module_groups import execution_group_for_module

        async with SessionLocal() as db:
            if await execution_group_for_module(db, module_id) is not None:
                return True
        loaded = await self._load_validated_module(module_id)
        if loaded is None:
            return False
        module, start_time, end_time, cycle, sub_value = loaded

        if self._module_refreshes.get(module_id) is not token:
            return False
        try:
            schedule = await ensure_current_schedule(module_id)
        except Exception:
            logger.exception("模块 %s 生成本期随机时间失败", module.key)
            if self._scheduler is None:
                return False
            schedule = None

        if self._module_refreshes.get(module_id) is not token:
            return False
        if self._scheduler is None:
            return True
        now = datetime.now(timezone.utc)
        today = now.astimezone(settings.timezone_info).date()
        self._schedule_plan_job(module, cycle, sub_value)
        self._schedule_execution_job(
            module, schedule, start_time, end_time, cycle, sub_value, now
        )
        self._schedule_fallback_job(
            module, schedule, start_time, end_time, cycle, sub_value, today, now
        )
        return True

    def _make_plan_job(self, module_id: int):
        async def job() -> None:
            try:
                await self.refresh_module(module_id)
                await self._plan_unified_batch()
            except Exception:
                logger.exception("模块 %s 周期随机时间生成任务失败", module_id)

        return job

    def _make_execution_job(self, plan: ScheduleIdentity):
        async def job() -> None:
            await self._execute_schedule(plan)

        return job

    def _make_fallback_job(self, module_id: int):
        async def job() -> None:
            try:
                await self._run_fallback(module_id)
            except Exception:
                logger.exception("模块 %s 随机时间兜底任务失败", module_id)
                await self._hourly_retry()

        return job

    async def _run_fallback(self, module_id: int) -> None:
        schedule, created = await apply_fallback(module_id)
        if not created or schedule is None:
            return
        module = await self._load_module(module_id)
        if module is None:
            return
        local_time = schedule.scheduled_at.astimezone(settings.timezone_info)
        logger.warning(
            "模块 %s 随机时间生成失败，已使用兜底时间 %s",
            module.key,
            local_time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        if module.push_enabled:
            try:
                await notify_module(
                    module_id,
                    event="schedule_failure",
                    status_text="失败",
                    result=(
                        f"随机时间生成失败，已使用时间窗中点兜底："
                        f"{local_time.strftime('%Y-%m-%d %H:%M:%S')}"
                    ),
                    account="—",
                    duration="—",
                    error="本期随机时间未能按时生成",
                    summary="随机时间生成失败",
                )
            except Exception:
                logger.exception("发送随机时间生成失败推送时出错（模块 %s）", module_id)

        # Register the fallback execution and repair any missing plan job.
        await self.refresh_module(module_id)
        await self._plan_unified_batch()

    async def _execute_schedule(self, plan: ScheduleIdentity) -> None:
        if not await claim_schedule_for_execution(plan):
            return
        module_id = plan.owner_id
        status, note = SCHEDULE_MISSED, "调度执行被中断"
        try:
            log_id = await run_scheduled(module_id, plan=plan)
            if log_id is None:
                note = "模块已变更、不可用或正在执行，跳过了本次计划"
            else:
                status, note = SCHEDULE_EXECUTED, "定时执行已完成"
        except Exception as exc:
            logger.exception("模块 %s 定时执行失败", module_id)
            note = f"调度执行异常：{type(exc).__name__}"
        finally:
            completed = await mark_schedule_finished(plan, status=status, note=note)
            if completed and plan.scheduled_at.astimezone(settings.timezone_info).time() == time.min:
                await self._make_plan_job(module_id)()

    async def _hourly_retry(self) -> None:
        """At each hour, repair missing module and execution-group schedules."""
        if self._scheduler is None:
            return
        async with SessionLocal() as db:
            modules = (
                (
                    await db.execute(
                        select(Module).where(
                            Module.enabled.is_(True), Module.load_error.is_(None)
                        )
                    )
                )
                .scalars()
                .all()
            )
        for module in modules:
            try:
                # Calling refresh for all modules is cheap and repairs missing
                # current-period schedules or in-memory jobs.
                await self.refresh_module(module.id)
            except Exception:
                logger.exception("整点调度补偿失败（模块 %s）", module.key)
        await self._retry_groups()
        await self.recover_retries()
        await self._plan_unified_batch()

    async def _retry_groups(self) -> None:
        """Repair fixed times and windows that start before the 00:05 planner."""
        if self._scheduler is None:
            return
        local_now = datetime.now(timezone.utc).astimezone(settings.timezone_info)
        async with SessionLocal() as db:
            groups = list(
                (
                    await db.execute(
                        select(ModuleGroup).where(
                            ModuleGroup.type == GROUP_TYPE_EXECUTION
                        )
                    )
                ).scalars()
            )
        for group in groups:
            if local_now.time() < GROUP_PLAN_TIME:
                try:
                    if not needs_advance_plan(group.start_time, group.end_time, GROUP_PLAN_TIME):
                        continue
                except ScheduleError:
                    logger.warning("执行分组 %s 规划时间无效", group.id)
                    continue
            await self._plan_group(group.id, refresh_report=False)

    async def reconcile(self, modules: list[Module]) -> int:
        if self._scheduler is None:
            return 0
        active_ids = {
            module.id for module in modules if module.enabled and not module.load_error
        }
        for job in list(self._scheduler.get_jobs()):
            if not job.id.startswith(MODULE_JOB_PREFIX):
                continue
            try:
                job_module_id = int(job.id[len(MODULE_JOB_PREFIX) :].split(":", 1)[0])
            except ValueError:
                continue
            if job_module_id not in active_ids:
                self.unschedule_module(job_module_id)
        count = 0
        for module in modules:
            if module.enabled and not module.load_error:
                if await self.refresh_module(module.id):
                    count += 1
            else:
                self.unschedule_module(module.id)
        # A repaired module can still have a valid persisted timeout retry.
        await self.recover_retries()
        return count

    def _group_id(self, group_id: int) -> str:
        return f"{GROUP_JOB_PREFIX}{group_id}:exec"

    def _group_plan_id(self, group_id: int) -> str:
        return f"{GROUP_JOB_PREFIX}{group_id}:plan"

    def unschedule_group(self, group_id: int) -> None:
        if self._scheduler is None:
            return
        for job_id in (self._group_id(group_id), self._group_plan_id(group_id)):
            if self._scheduler.get_job(job_id) is None:
                continue
            try:
                self._scheduler.remove_job(job_id)
            except Exception:
                logger.debug("移除分组调度任务失败：%s", job_id, exc_info=True)

    def _next_group_plan_at(self, group: ModuleGroup) -> datetime | None:
        local_now = datetime.now(timezone.utc).astimezone(settings.timezone_info)
        try:
            occurrence = next_occurrence(
                group.repeat_cycle or "daily",
                local_now.date() + timedelta(days=1),
                group.repeat_sub_value or "",
            )
        except ScheduleError as exc:
            logger.warning("执行分组 %s 周期配置无效：%s", group.name, exc)
            return None
        return datetime.combine(
            occurrence, GROUP_PLAN_TIME, tzinfo=settings.timezone_info
        )

    def _schedule_group_plan_job(self, group: ModuleGroup) -> bool:
        if self._scheduler is None:
            return False
        plan_at = self._next_group_plan_at(group)
        if plan_at is None:
            return False
        try:
            self._scheduler.add_job(
                self._plan_group,
                trigger=DateTrigger(run_date=plan_at),
                args=[group.id],
                id=self._group_plan_id(group.id),
                name=f"执行分组 {group.name} 下期计划",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )
            return True
        except Exception:
            logger.exception("注册执行分组 %s 下期计划任务失败", group.id)
            return False

    async def refresh_group(self, group_id: int) -> bool:
        """Register a snapshot, keeping the original time for late and early plans."""
        from .module_groups import is_group_executing

        async with group_plan_lock(group_id):
            if is_group_executing(group_id):
                return False
            self.unschedule_group(group_id)
            async with SessionLocal() as db:
                group = await db.get(ModuleGroup, group_id)
                if group is None or group.type != GROUP_TYPE_EXECUTION:
                    return False
                try:
                    row = await ensure_group_schedule(db, group)
                except ScheduleError as exc:
                    logger.warning("执行分组 %s 时间无效：%s", group.name, exc)
                    return False
            plan_scheduled = self._schedule_group_plan_job(group)
            if row is None or self._scheduler is None:
                return plan_scheduled
            plan = ScheduleIdentity.of(row)
            self._scheduler.add_job(
                self._run_group,
                trigger=DateTrigger(run_date=plan.scheduled_at),
                args=[group_id, plan],
                id=self._group_id(group_id),
                name=f"执行分组 {group.name}",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=SCHEDULE_MISFIRE_GRACE_SECONDS,
            )
            return True

    async def reconcile_groups(self) -> int:
        if self._scheduler is None:
            return 0
        async with SessionLocal() as db:
            groups = list((await db.execute(select(ModuleGroup))).scalars().all())
        count = 0
        for group in groups:
            if group.type == GROUP_TYPE_EXECUTION:
                if await self.refresh_group(group.id):
                    count += 1
            else:
                self.unschedule_group(group.id)
        return count

    async def _run_group(self, group_id: int, plan: ScheduleIdentity) -> None:
        try:
            from .module_groups import GroupExecutionBusyError, execute_execution_group

            await execute_execution_group(group_id, scheduled=True, plan=plan)
        except GroupExecutionBusyError:
            logger.info("执行分组 %s 正在运行，本轮定时触发跳过", group_id)
        except Exception:
            logger.exception("执行分组运行失败：%s", group_id)

    async def _plan_group(self, group_id: int, *, refresh_report: bool = True) -> None:
        try:
            await self.refresh_group(group_id)
            if refresh_report:
                await self._plan_unified_batch()
        except Exception:
            logger.exception("执行分组 %s 下期计划失败", group_id)
            self._schedule_group_plan_retry(group_id)

    def _schedule_group_plan_retry(self, group_id: int) -> bool:
        if self._scheduler is None:
            return False
        run_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        try:
            self._scheduler.add_job(
                self._plan_group,
                trigger=DateTrigger(run_date=run_at),
                args=[group_id],
                id=self._group_plan_id(group_id),
                name=f"执行分组 {group_id} 下期计划重试",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )
            return True
        except Exception:
            logger.exception("执行分组 %s 计划重试注册失败", group_id)
            return False

    def remove_unified_main_job(self, cycle_id: str) -> None:
        if self._scheduler is None:
            return
        job_id = f"system:unified-main:{cycle_id}"
        if self._scheduler.get_job(job_id) is not None:
            self._scheduler.remove_job(job_id)

    async def plan_unified_batch(self) -> None:
        """Foreground callers must be able to distinguish failure from an empty plan."""
        async with self._unified_plan_lock:
            self._unified_plan_pending = True
            try:
                batch = await configure_daily_batch()
                if (batch is not None and batch.status == "pending" and batch.trigger_at is not None
                        and batch.delivery_started_at is None and self._scheduler is not None
                        and batch.trigger_at > datetime.now(timezone.utc)):
                    run_date = batch.trigger_at.astimezone(settings.timezone_info)
                    self._scheduler.add_job(
                        self._run_unified_main,
                        trigger=DateTrigger(run_date=run_date), args=[batch.cycle_id],
                        id=f"system:unified-main:{batch.cycle_id}",
                        name=f"统一推送主触发 {batch.cycle_id}", replace_existing=True,
                        max_instances=1, coalesce=True, misfire_grace_time=300,
                    )
                    logger.info("已注册统一推送主触发 %s → %s", batch.cycle_id, run_date)
                await self.refresh_unified_sweep(strict=True)
            except Exception:
                # A failed registration must not remove the only path to recovery.
                if self.running and self._scheduler is not None and not self._scheduler.get_job(UNIFIED_SWEEP_JOB_ID):
                    self._install_sweep(datetime.now(timezone.utc) + UNIFIED_SWEEP_MAX_IDLE)
                raise
            self._unified_plan_pending = False

    async def _run_unified_main(self, cycle_id: str) -> None:
        try:
            from .push_pool import FLUSH_MAIN, flush_batch

            if not self._unified_plan_pending:
                await flush_batch(cycle_id, mode=FLUSH_MAIN, wait_for_retries=True, scheduled=True)
        except Exception:
            logger.exception("统一推送主触发失败：%s", cycle_id)
        finally:
            await self.refresh_unified_sweep()

    async def _plan_unified_batch(self) -> None:
        try:
            await self.plan_unified_batch()
        except Exception:
            logger.exception("计算统一推送时间失败，下一次检查将重试")

    async def _ensure_unified_batch(self) -> None:
        await self._plan_unified_batch()

    async def _sweep_unified_batches(self) -> None:
        try:
            if self._unified_plan_pending:
                await self.plan_unified_batch()
            await flush_due_batches()
        except Exception:
            logger.exception("统一推送批次超时检查失败")
        finally:
            await self.refresh_unified_sweep()

    async def _cleanup_logs(self) -> None:
        try:
            await purge_old_logs()
        except Exception:
            logger.exception("清理过期日志失败")


scheduler_service = SchedulerService()
