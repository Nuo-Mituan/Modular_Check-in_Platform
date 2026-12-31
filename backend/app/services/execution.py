"""Module execution pipeline: multi-account serial runs, logs and notifications."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import time
import traceback
from collections.abc import AsyncIterator, Callable
from contextvars import copy_context
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..contracts import RetryAccount
from ..crypto import EncryptionContext, ParameterDecryptionError, parameter_cipher
from ..database import SessionLocal
from ..models import (
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCESS,
    TRIGGER_MANUAL,
    TRIGGER_RETRY,
    TRIGGER_SCHEDULE,
    TRIGGER_TEST,
    ExecutionLog,
    Module,
)
from ..module_loader import (
    get_module_physical_path,
    ModuleConfig,
    ModuleConfigError,
    account_display,
    account_identity,
    load_runner_async,
    normalize_accounts,
    parse_config_file,
    unload_runner,
    validate_and_normalize_params,
)
from ..timeutils import utcnow
from .ownership import owner_user_id
from .preferences import developer_mode_enabled
from .redaction import collect_sensitive_values, redact_text, sensitive_values
from .capture import OutputCapture, capture_output
from .hub import hub
from .lock_registry import KeyLockRegistry
from .module_directories import finish_before_cancel
from .module_params import persist_cipher_upgrade
from .module_retries import (
    RetryAttempt,
    cancel_retry,
    claim_retry,
    clear_recovered_timeouts,
    finish_retry,
    is_network_timeout,
    restore_claimed_retry,
    store_next_retry,
)
from .push import send_independent_module
from .push_pool import record_unified_result
from .schedules import ScheduleIdentity, owns_running_schedule

logger = logging.getLogger(__name__)

_module_locks = KeyLockRegistry[int](max_unlocked=256)
_background_tasks: set[asyncio.Task] = set()
_RETRY_DEADLINE_MESSAGE = "已到统一推送兜底时间，停止重试"


class ExecutionError(RuntimeError):
    pass


class DeveloperModeDisabledError(ExecutionError):
    """Raised when a test execution is attempted without developer mode."""


class ExecutionBusyError(ExecutionError):
    pass


class ExecutionRejectedError(ExecutionError):
    pass


@dataclass(frozen=True)
class ModuleIdentity:
    """A module ID alone can name a different installation after deletion."""

    key: str
    created_at: datetime
    directory: str

    @classmethod
    def of(cls, module: Module) -> ModuleIdentity:
        return cls(module.key, module.created_at, module.directory_name or module.key)


@dataclass
class AccountResult:
    index: int
    account_id: str
    display: str
    success: bool
    message: str
    duration_ms: int
    error: str = ""
    retryable: bool = False
    deadline_reached: bool = False

    def for_retry(self) -> RetryAccount:
        return RetryAccount(
            account_id=self.account_id, success=self.success,
            message=self.message, error=self.error,
            duration_ms=self.duration_ms, retryable=self.retryable,
        )


@dataclass
class ExecutionOutcome:
    status: str
    message: str
    cancelled: bool = False
    total_accounts: int = 0
    success_accounts: int = 0
    failed_accounts: int = 0
    account_results: list[AccountResult] = field(default_factory=list)


def _lock_for(module_id: int) -> asyncio.Lock:
    return _module_locks.get(module_id)


@asynccontextmanager
async def module_operation_guard(module_id: int, *, busy_message: str) -> AsyncIterator[None]:
    """Exclude launches and membership edits. Callers take any group guard first."""
    lock = _lock_for(module_id)
    if lock.locked():
        raise ExecutionBusyError(busy_message)
    async with lock:
        yield


@asynccontextmanager
async def module_deletion_guard(module_id: int) -> AsyncIterator[None]:
    async with module_operation_guard(module_id, busy_message="模块正在执行，请等待结束后再删除"):
        yield


def is_module_running(module_id: int) -> bool:
    lock = _module_locks.get(module_id)
    return bool(lock and lock.locked())


_active_runs: set[int] = set()


def running_module_count() -> int:
    return len(_active_runs)


def active_task_count() -> int:
    return len(_background_tasks)


async def shutdown_background_tasks(timeout: float = 5.0) -> None:
    tasks = [task for task in _background_tasks if not task.done()]
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        logger.warning("后台执行未在 %.1f 秒内退出，重新取消 %d 项", timeout, len(pending))
        for task in pending:
            task.cancel()
        _, remaining = await asyncio.wait(pending, timeout=min(1.0, timeout))
        if remaining:
            logger.error("后台执行仍未停止：%s", [task.get_name() for task in remaining])


def track_background_task(task: asyncio.Task, lock: asyncio.Lock) -> None:
    """Keep the worker alive until shutdown and release exactly its launch lock."""
    _background_tasks.add(task)

    def on_done(completed: asyncio.Task) -> None:
        # A task cancelled before its first instruction never enters _execute.
        lock.release()
        _background_tasks.discard(completed)
        if completed.cancelled():
            return
        try:
            error = completed.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            logger.error(
                "后台执行任务异常退出",
                exc_info=(type(error), error, error.__traceback__),
            )

    task.add_done_callback(on_done)


async def _create_log(module: Module, trigger: str) -> ExecutionLog:
    now = utcnow()
    log = ExecutionLog(
        module_id=module.id,
        module_key=module.key,
        module_name=f"[TEST] {module.name}" if trigger == TRIGGER_TEST else module.name,
        trigger=trigger,
        status=STATUS_RUNNING,
        started_at=now,
    )
    module.last_run_at = now
    module.last_status = STATUS_RUNNING
    return log


async def launch_manual_execution(
    module_id: int, *, expected: ModuleIdentity | None = None,
) -> int:
    """Start a manual run in the background and return the execution log id."""
    return await _launch_execution(module_id, TRIGGER_MANUAL, expected=expected)


async def launch_test_execution(
    module_id: int, user_id: int, *, expected: ModuleIdentity | None = None,
) -> int:
    """Start a developer-mode test run; permission is enforced server-side."""
    async with SessionLocal() as db:
        if not await developer_mode_enabled(db, user_id):
            raise DeveloperModeDisabledError("请先在设置中开启开发者选项")
    return await _launch_execution(module_id, TRIGGER_TEST, expected=expected)


@dataclass(frozen=True)
class CommittedExecution:
    log_id: int
    status: str


@dataclass
class _StartedExecution:
    module_id: int
    identity: ModuleIdentity
    log_id: int
    started_at: datetime
    trigger: str
    retry: RetryAttempt | None
    taken: bool = False

    async def run(
        self, *, suppress_push: bool = False, cycle_id: str | None = None,
    ) -> CommittedExecution:
        self.taken = True
        _active_runs.add(self.module_id)
        try:
            return await _execute(
                self.module_id, self.log_id, self.started_at, self.trigger, self.identity.key,
                suppress_push=suppress_push or bool(self.retry and not self.retry.notify),
                retry=self.retry, cycle_id=cycle_id,
            )
        finally:
            _active_runs.discard(self.module_id)

    async def recover(self) -> None:
        if not self.taken:
            await finish_before_cancel(_recover_unconfirmed_attempt(
                self.module_id, self.log_id, self.identity.key, self.started_at,
                utcnow(), 0, self.retry, launch=self,
            ))


async def _start_target(
    db: AsyncSession, module_id: int, *, background: bool, expected: ModuleIdentity | None,
    plan: ScheduleIdentity | None, retry_target: tuple[ModuleIdentity | None, int | None] | None,
) -> Module | None:
    if plan is not None and (plan.owner_id != module_id or not await owns_running_schedule(db, plan)):
        return None
    module = await db.get(Module, module_id)
    if background:
        if module is None:
            raise ExecutionRejectedError("模块不存在或已被删除")
        if expected is not None and ModuleIdentity.of(module) != expected:
            raise ExecutionBusyError("模块已变更，请刷新后再执行")
        if module.load_error:
            raise ExecutionRejectedError(
                f"模块当前不可执行：{module.load_error}。请修复模块文件后重新扫描。"
            )
        return module
    if retry_target is not None and module is not None:
        from .module_groups import execution_group_for_module

        identity, group_id = retry_target
        if ModuleIdentity.of(module) != identity or await execution_group_for_module(db, module_id) != group_id:
            return None
    if module is None or not module.enabled:
        if retry_target is not None:
            await cancel_retry(db, module_id)
            await db.commit()
        return None
    # A suspended retry survives a scan error until the installation is repaired.
    return None if module.load_error else module


async def _start_attempt(
    module_id: int, trigger: str, *, background: bool = False,
    expected: ModuleIdentity | None = None, plan: ScheduleIdentity | None = None,
    retry_target: tuple[ModuleIdentity | None, int | None] | None = None,
) -> _StartedExecution | None:
    launch = None
    try:
        async with SessionLocal() as db:
            module = await _start_target(
                db, module_id, background=background, expected=expected,
                plan=plan, retry_target=retry_target,
            )
            if module is None:
                return None
            retry = None
            if retry_target is not None:
                retry = await claim_retry(db, module, utcnow())
                if retry is None:
                    await db.commit()
                    return None
            elif trigger != TRIGGER_TEST:
                await cancel_retry(db, module_id)
            log = await _create_log(module, trigger)
            if retry is not None:
                log.retry_group_id = retry.group_id
            db.add(log)
            await db.flush()
            launch = _StartedExecution(
                module_id, ModuleIdentity.of(module), log.id, log.started_at, trigger, retry,
            )
            await finish_before_cancel(db.commit())
        if trigger in (TRIGGER_MANUAL, TRIGGER_SCHEDULE):
            from .scheduler import scheduler_service

            scheduler_service.unschedule_retry(module_id)
        hub.begin(launch.log_id)
        return launch
    except BaseException:
        # A failed COMMIT acknowledgement, session exit or hub setup may follow
        # a successful COMMIT. Check from a new transaction under the same lock.
        if launch is not None:
            await launch.recover()
        raise


async def _launch_execution(
    module_id: int, trigger: str, *, expected: ModuleIdentity | None = None,
) -> int:
    lock = _lock_for(module_id)
    if lock.locked():
        raise ExecutionBusyError("该模块正在执行中，请等待本次执行结束")
    await lock.acquire()
    launch = None
    try:
        launch = await _start_attempt(module_id, trigger, background=True, expected=expected)
        assert launch is not None
        worker = launch.run()
        try:
            task = asyncio.create_task(worker, name=f"module-run:{launch.log_id}")
        except BaseException:
            worker.close()
            raise
        # Shutdown can see the worker immediately. The launcher owns cleanup
        # until the worker actually enters run(), including pre-start cancellation.
        _background_tasks.add(task)
        try:
            await asyncio.sleep(0)
            if not launch.taken:
                raise asyncio.CancelledError
        finally:
            if launch.taken:
                track_background_task(task, lock)
            else:
                task.cancel()
                _background_tasks.discard(task)
        return launch.log_id
    finally:
        if launch is None or not launch.taken:
            try:
                if launch is not None:
                    await launch.recover()
            finally:
                lock.release()


async def run_scheduled(
    module_id: int, *, suppress_push: bool = False, timeout_retry: bool = False,
    trigger: str = TRIGGER_SCHEDULE, plan: ScheduleIdentity | None = None,
) -> int | None:
    """Preserve the scheduler's public log ID result."""
    result = await run_scheduled_result(
        module_id, suppress_push=suppress_push, timeout_retry=timeout_retry, trigger=trigger, plan=plan,
    )
    return result.log_id if result is not None else None


async def run_scheduled_result(
    module_id: int, *, suppress_push: bool = False, timeout_retry: bool = False,
    trigger: str = TRIGGER_SCHEDULE, plan: ScheduleIdentity | None = None,
    cycle_id: str | None = None,
) -> CommittedExecution | None:
    """Return only a confirmed outcome. History may be purged immediately after commit."""
    if not timeout_retry:
        if trigger not in {TRIGGER_MANUAL, TRIGGER_SCHEDULE}:
            raise ExecutionRejectedError("无效的执行来源")
        return await _run_scheduled(
            module_id, suppress_push, trigger=trigger, plan=plan,
            cycle_id=plan.period_start.isoformat() if plan else cycle_id,
        )

    from .module_groups import (
        GroupExecutionBusyError,
        execution_group_for_module,
        group_operation_guard,
    )

    async with SessionLocal() as db:
        module = await db.get(Module, module_id)
        expected = ModuleIdentity.of(module) if module is not None else None
        group_id = await execution_group_for_module(db, module_id)
    guard = group_operation_guard(group_id) if group_id is not None else nullcontext()
    try:
        async with guard:
            return await _run_scheduled(
                module_id, suppress_push, trigger=TRIGGER_RETRY, retry_target=(expected, group_id),
            )
    except GroupExecutionBusyError:
        return None


async def _run_scheduled(
    module_id: int, suppress_push: bool, *, trigger: str, cycle_id: str | None = None,
    plan: ScheduleIdentity | None = None,
    retry_target: tuple[ModuleIdentity | None, int | None] | None = None,
) -> CommittedExecution | None:
    lock = _lock_for(module_id)
    if lock.locked():
        logger.info("模块 %s 仍在执行，跳过本次定时触发", module_id)
        return None
    async with lock:
        launch = await _start_attempt(module_id, trigger, plan=plan, retry_target=retry_target)
        if launch is None:
            return None
        return await launch.run(suppress_push=suppress_push, cycle_id=cycle_id)

@dataclass
class _SyncWorker:
    abandoned: asyncio.Future[object] | None = None

    async def drain(self) -> bool:
        """Ignore late values/errors. A second cancellation still wins over a timeout."""
        future = self.abandoned
        if future is None:
            return False
        cancelled = False
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        if not future.cancelled() and future.exception() is None:
            value = future.result()
            if inspect.iscoroutine(value):
                value.close()
        return cancelled


async def _invoke_run(
    run: Callable[[dict[str, object]], object], params: dict[str, object], worker: _SyncWorker,
) -> object:
    if inspect.iscoroutinefunction(run):
        return await run(params)
    # Keep the executor future separate from task cancellation. Propagate the
    # same output and redaction context as asyncio.to_thread.
    future = asyncio.get_running_loop().run_in_executor(None, copy_context().run, run, params)
    try:
        result = await asyncio.shield(future)
    except asyncio.CancelledError:
        worker.abandoned = future
        raise
    if inspect.isawaitable(result):
        return await result
    return result

def _coerce_success(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "ok"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
        raise ExecutionRejectedError("success 字段必须是布尔值")
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ExecutionRejectedError("success 字段必须是布尔值")


def _normalize_message(result: dict[str, object], success: bool) -> str:
    message = result.get("message") or result.get("msg") or (
        "执行成功" if success else "执行失败"
    )
    message = str(message).strip() or ("执行成功" if success else "执行失败")
    return message[:4000] + "…" if len(message) > 4000 else message


def _extras_text(result: dict[str, object]) -> str | None:
    extras = {
        key: value
        for key, value in result.items()
        if key not in {"success", "message", "msg"}
    }
    if not extras:
        return None
    try:
        text = json.dumps(extras, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - default=str covers most
        text = str(extras)
    return text[:8000] + "…" if len(text) > 8000 else text


def _normalize_result(result: object) -> tuple[bool, str, str | None]:
    if not isinstance(result, dict):
        raise ExecutionRejectedError(
            "run(params) 必须返回 dict，例如 {'success': True, 'message': '签到成功'}"
        )
    if "success" not in result:
        raise ExecutionRejectedError("run(params) 的返回值缺少必需字段 success")
    success = _coerce_success(result.get("success"))
    return success, _normalize_message(result, success), _extras_text(result)

def _load_accounts(
    config: ModuleConfig, module: Module, encryption_context: EncryptionContext
) -> list[dict[str, object]]:
    if config.multi_account:
        if module.accounts_encrypted:
            raw, _ = parameter_cipher.decrypt_accounts(
                module.accounts_encrypted, encryption_context
            )
        elif module.params_encrypted:
            raw = [
                {
                    "id": f"legacy-{module.id}",
                    "label": "",
                    "params": parameter_cipher.decrypt(
                        module.params_encrypted, encryption_context
                    ),
                }
            ]
        else:
            raw = []
        if not isinstance(raw, list) or not raw:
            raise ExecutionRejectedError("多账号模块尚未配置账号，请先在配置页添加账号")
        normalized = normalize_accounts(config, raw)
        for entry in normalized:
            entry["display"] = account_display(config, entry)
        return normalized

    params = validate_and_normalize_params(
        config,
        parameter_cipher.decrypt(module.params_encrypted, encryption_context),
    )
    return [
        {
            "id": "single",
            "label": "",
            "params": params,
            "display": account_identity(config, params),
        }
    ]


def _aggregate(results: list[AccountResult]) -> tuple[str, str, int, int]:
    total = len(results)
    success_count = sum(1 for item in results if item.success)
    failed_count = total - success_count

    if total == 1:
        message = results[0].message
    elif success_count == total:
        message = f"全部 {total} 个账号签到成功"
    elif success_count == 0:
        message = f"全部 {total} 个账号签到失败"
    else:
        message = f"{total} 个账号中 {success_count} 个成功、{failed_count} 个失败"

    status = STATUS_SUCCESS if total > 0 and success_count == total else STATUS_FAILED
    return status, message, success_count, failed_count



async def _load_execution_module(
    module_id: int,
) -> tuple[Module, EncryptionContext]:
    """Load a module and lazily upgrade v1 ciphertext before execution."""
    async with SessionLocal() as db:
        module = await db.get(Module, module_id)
        if module is None:
            raise ExecutionRejectedError("模块不存在或已被删除")
        context = EncryptionContext(
            user_id=await owner_user_id(db),
            module_key=module.key,
            account_index=-1,
        )
        new_params = new_accounts = None
        if module.params_encrypted and not parameter_cipher.is_v2(
            module.params_encrypted
        ):
            params = parameter_cipher.decrypt(module.params_encrypted, context)
            new_params = parameter_cipher.encrypt(params, context)
        if module.accounts_encrypted:
            accounts, accounts_upgraded = parameter_cipher.decrypt_accounts(
                module.accounts_encrypted, context
            )
            if accounts_upgraded:
                new_accounts = parameter_cipher.encrypt_accounts(accounts, context)
        await persist_cipher_upgrade(db, module, params=new_params, accounts=new_accounts)
        # All fields used after the session closes are loaded.
        return module, context


def _write_execution_header(
    module_name: str, trigger: str, capture: OutputCapture
) -> None:
    trigger_label = {
        TRIGGER_MANUAL: "手动执行",
        TRIGGER_SCHEDULE: "定时执行",
        TRIGGER_TEST: "手动测试",
        TRIGGER_RETRY: "超时重试",
    }.get(trigger, "执行")
    capture.writeline("=" * 68)
    capture.writeline(f"{module_name}  ·  {trigger_label}")
    capture.writeline(
        f"开始时间：{datetime.now(settings.timezone_info):%Y-%m-%d %H:%M:%S}"
    )
    capture.writeline("=" * 68)


@dataclass(frozen=True)
class _AccountBudget:
    seconds: int | None
    deadline: datetime | None
    scope: asyncio.Timeout
    limited_by_deadline: bool

    @classmethod
    def start(cls, seconds: int | None, deadline: datetime | None) -> _AccountBudget:
        limit: float | None = seconds or None
        limited_by_deadline = False
        if deadline is not None:
            remaining = (deadline - utcnow()).total_seconds()
            if limit is None or remaining <= limit:
                limit = max(0.0, remaining)
                limited_by_deadline = True
        return cls(seconds, deadline, asyncio.timeout(limit), limited_by_deadline)

    def deadline_reached(self) -> bool:
        return self.deadline is not None and (
            utcnow() >= self.deadline or (self.limited_by_deadline and self.scope.expired())
        )

    def check(self) -> None:
        if self.scope.expired() or self.deadline_reached():
            raise TimeoutError

    def timeout_failure(self, exc: TimeoutError, loaded: bool) -> tuple[str, bool]:
        if self.deadline_reached():
            return _RETRY_DEADLINE_MESSAGE, False
        if loaded and not self.scope.expired() and is_network_timeout(str(exc)):
            return str(exc)[:4000], True
        return f"账号执行超时（超过 {self.seconds} 秒）", False


def _account_failure(
    exc: Exception, *, loaded: bool, budget: _AccountBudget, capture: OutputCapture,
) -> tuple[str, bool]:
    """Return the user-facing reason and whether this account can be retried."""
    if isinstance(exc, TimeoutError):
        message, retryable = budget.timeout_failure(exc, loaded)
    elif isinstance(exc, (ModuleConfigError, ParameterDecryptionError)):
        message, retryable = str(exc) or type(exc).__name__, False
    elif isinstance(exc, ExecutionRejectedError):
        message, retryable = str(exc), False
    elif isinstance(exc, httpx.TimeoutException):
        reason = "连接超时" if isinstance(exc, httpx.ConnectTimeout) else "请求超时"
        message, retryable = f"{reason}（{type(exc).__name__}）", loaded
    else:
        message = f"{type(exc).__name__}: {exc}"
        capture.writeline("[异常] 账号执行过程中发生未处理错误：")
        capture.writeline(traceback.format_exc())
        return message, loaded and is_network_timeout(message)
    capture.writeline(f"[错误] {message}")
    return message, retryable


def _apply_account_response(result: AccountResult, raw: object, capture: OutputCapture) -> None:
    result.success, result.message, extra = _normalize_result(raw)
    if not result.success:
        error = raw.get("error") if isinstance(raw, dict) else None
        if is_network_timeout(error):
            result.error = str(error)[:4000]
        result.retryable = is_network_timeout(result.message) or bool(result.error)
    if extra:
        capture.writeline(f"[返回数据] {extra}")


def _finish_account(
    result: AccountResult, budget: _AccountBudget, *, started: float, cancelled: bool,
) -> None:
    # Check once more after cleanup. A late result cannot revive an expired retry.
    result.duration_ms = int((time.perf_counter() - started) * 1000)
    result.deadline_reached = budget.deadline_reached()
    if not cancelled and result.deadline_reached:
        result.success = result.retryable = False
        result.message = result.error = _RETRY_DEADLINE_MESSAGE
    result.display = redact_text(result.display)
    result.message = redact_text(result.message)
    result.error = redact_text(result.error)


async def _run_one_account(
    *,
    module_key: str,
    module_directory: str | None,
    index: int,
    total: int,
    account: dict[str, object],
    capture: OutputCapture,
    timeout: int | None,
    deadline: datetime | None,
) -> tuple[AccountResult, bool]:
    display = str(account.get("display") or "未提供账号标识")
    capture.writeline("-" * 68)
    capture.writeline(
        f"[账号 {index}/{total}] {display} · 开始执行 "
        f"{datetime.now(settings.timezone_info):%H:%M:%S}"
    )
    started = time.perf_counter()
    result = AccountResult(index, str(account.get("id") or ""), display, False, "执行失败", 0)
    budget = _AccountBudget.start(timeout, deadline)
    runner = None
    worker = _SyncWorker()
    cancelled = False
    try:
        budget.check()
        async with budget.scope:
            runner = await load_runner_async(module_key, module_directory)
            budget.check()
            raw = await _invoke_run(runner.run, account["params"], worker)  # type: ignore[arg-type]
        budget.check()
        _apply_account_response(result, raw, capture)
    except asyncio.CancelledError:
        cancelled = True
        result.message = result.error = "执行被取消"
    except Exception as exc:
        result.success = False
        result.message, result.retryable = _account_failure(
            exc, loaded=runner is not None, budget=budget, capture=capture,
        )
        result.error = result.message
    finally:
        if runner is not None:
            try:
                # Classify a timeout immediately, but keep the package, capture and
                # module lock until the last instruction of a sync entry has exited.
                if await worker.drain():
                    cancelled = True
                    result.message = result.error = "执行被取消"
            finally:
                unload_runner(runner)
    _finish_account(result, budget, started=started, cancelled=cancelled)
    capture.writeline(
        f"[账号 {index}/{total}] {'成功' if result.success else '失败'} · "
        f"{result.message}（{result.duration_ms} ms）"
    )
    return result, cancelled


async def _run_accounts(
    module_key: str,
    module_directory: str | None,
    accounts: list[dict[str, object]],
    capture: OutputCapture,
    timeout: int | None,
    previous: dict[str, RetryAccount],
    deadline: datetime | None,
) -> tuple[list[AccountResult], bool]:
    results: list[AccountResult] = []
    total = len(accounts)
    ran_account = False
    deadline_reached = False
    for index, account in enumerate(accounts, start=1):
        account_id = str(account.get("id") or "")
        prior = previous.get(account_id)
        should_run = prior is None or prior["retryable"]
        if should_run and ran_account and not deadline_reached:
            delay = random.SystemRandom().uniform(
                settings.account_interval_min_seconds,
                settings.account_interval_max_seconds,
            )
            if deadline is not None:
                delay = min(delay, (deadline - utcnow()).total_seconds())
            if delay > 0:
                capture.writeline(f"等待 {delay:.0f} 秒后执行下一个账号 …")
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    return results, True
        deadline_reached = deadline_reached or (deadline is not None and utcnow() >= deadline)
        if prior is not None and (not should_run or deadline_reached):
            display = redact_text(account.get("display") or "未提供账号标识")
            result = AccountResult(
                index, account_id, display, prior["success"], prior["message"], prior["duration_ms"],
                prior["error"], prior["retryable"],
            )
            results.append(result)
            capture.writeline(
                f"[账号 {index}/{total}] {display} · {result.message}（沿用此前结果）"
            )
            continue
        result, cancelled = await _run_one_account(
            module_key=module_key,
            module_directory=module_directory,
            index=index,
            total=total,
            account=account,
            capture=capture,
            timeout=timeout,
            deadline=deadline,
        )
        ran_account = True
        deadline_reached = result.deadline_reached
        results.append(result)
        if cancelled:
            return results, True
    return results, False


def _cancelled_outcome(results: list[AccountResult], total: int) -> ExecutionOutcome:
    return ExecutionOutcome(
        status=STATUS_FAILED,
        message="执行被取消（服务可能正在关闭）",
        cancelled=True,
        total_accounts=total,
        account_results=results,
        success_accounts=sum(1 for item in results if item.success),
        failed_accounts=sum(1 for item in results if not item.success),
    )


async def _perform(
    module_id: int, trigger: str, capture: OutputCapture, retry: RetryAttempt | None,
) -> ExecutionOutcome:
    module, context = await _load_execution_module(module_id)
    module_key, module_name = module.key, module.name
    module_directory = module.directory_name or module.key
    _write_execution_header(module_name, trigger, capture)
    results: list[AccountResult] = []
    total = 0
    try:
        config = await asyncio.to_thread(
            lambda: parse_config_file(get_module_physical_path(module) / "config.json")
        )
        accounts = _load_accounts(config, module, context)
        previous = {item["account_id"]: item for item in retry.accounts} if retry else {}
        if retry is not None:
            accounts = [account for account in accounts if str(account.get("id")) in previous]
            if not any(previous[str(account.get("id"))]["retryable"] for account in accounts):
                raise ExecutionRejectedError("待重试账号已移除")
        sensitive = collect_sensitive_values(
            [spec.model_dump(mode="json") for spec in config.params],
            None,
            accounts,
        )
        with sensitive_values(sensitive), capture_output(capture):
            total = len(accounts)
            if config.multi_account:
                capture.writeline(
                    f"模式：多账号串行（{total} 个），"
                    f"账号间隔 {settings.account_interval_min_seconds}-"
                    f"{settings.account_interval_max_seconds} 秒"
                )
            else:
                capture.writeline(f"模式：单账号 · {accounts[0]['display']}")
            capture.writeline("")
            results, cancelled = await _run_accounts(
                module_key, module_directory, accounts, capture,
                module.execution_timeout_seconds if module.execution_timeout_seconds is not None else 300,
                previous, retry.deadline if retry else None,
            )
            if cancelled:
                return _cancelled_outcome(results, total)
            status, message, ok_count, failed_count = _aggregate(results)
            capture.writeline("")
            capture.writeline("=" * 68)
            capture.writeline(f"汇总：{message}")
            capture.writeline("=" * 68)
            return ExecutionOutcome(
                status=status,
                message=message,
                total_accounts=total,
                success_accounts=ok_count,
                failed_accounts=failed_count,
                account_results=results,
            )
    except asyncio.CancelledError:
        message = "执行被取消（服务可能正在关闭）"
        capture.writeline(f"\n[错误] {message}")
        return _cancelled_outcome(results, total)
    except (ModuleConfigError, ParameterDecryptionError, ExecutionRejectedError) as exc:
        message = str(exc) or exc.__class__.__name__
        capture.writeline(f"\n[错误] {message}")
        return ExecutionOutcome(
            status=STATUS_FAILED, message=message, account_results=results
        )
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        capture.writeline("\n[异常] 模块执行过程中发生未处理错误：")
        capture.writeline(traceback.format_exc())
        return ExecutionOutcome(
            status=STATUS_FAILED, message=message[:4000], account_results=results
        )


def _push_payload(outcome: ExecutionOutcome) -> dict[str, object]:
    total = outcome.total_accounts
    if total > 1:
        event = (
            "success"
            if outcome.failed_accounts == 0
            else ("partial_failure" if outcome.success_accounts > 0 else "failure")
        )
        account = f"{total} 个账号"
    else:
        event = "success" if outcome.status == STATUS_SUCCESS else "failure"
        account = (
            outcome.account_results[0].display if outcome.account_results else "—"
        )
    details_lines = [
        f"- 第 {item.index} 个（{item.display}）："
        f"{'成功' if item.success else '失败'} · {item.message}"
        for item in outcome.account_results
    ]
    failed = [item for item in outcome.account_results if not item.success]
    error = "; ".join(item.error or item.message for item in failed)[:1500]
    status_text = (
        "成功"
        if outcome.status == STATUS_SUCCESS
        else ("部分失败" if outcome.success_accounts > 0 else "失败")
    )
    return {
        "event": event,
        "status_text": status_text,
        "result": outcome.message,
        "account": account,
        "error": error,
        "summary": outcome.message,
        "details": "\n".join(details_lines),
    }


async def _record_unified_completion(
    module_id: int, outcome: ExecutionOutcome, trigger: str, *, cycle_id: str | None = None,
    retry_pending: bool = False,
) -> None:
    """Submit a scheduled module completion to the unified pool immediately.

    This is deliberately separate from notification rendering so a push
    template/config failure cannot prevent the pool row from being written.
    """
    if trigger not in {TRIGGER_SCHEDULE, TRIGGER_RETRY}:
        return
    try:
        async with SessionLocal() as db:
            module = await db.get(Module, module_id)
            if module is None or not bool(module.push_unified):
                return
            from .module_groups import execution_group_for_module

            if await execution_group_for_module(db, module_id) is not None:
                return
        details = str(_push_payload(outcome).get("details", ""))
        await record_unified_result(
            module_id,
            status=outcome.status,
            message=outcome.message,
            details=details,
            trigger=trigger,
            cycle_id=cycle_id,
            defer_early=retry_pending or trigger == TRIGGER_RETRY,
            owner_created_at=module.created_at,
        )
    except Exception:
        logger.exception("写入统一推送池失败（模块 %s）", module_id)


async def _send_execution_notification(
    module_id: int, outcome: ExecutionOutcome, duration_ms: int, trigger: str,
    *, cycle_id: str | None = None,
) -> None:
    # Manual executions are silent. Developer tests use an independent push.
    if trigger == TRIGGER_MANUAL:
        return
    await _record_unified_completion(module_id, outcome, trigger, cycle_id=cycle_id)
    payload = {
        key: redact_text(value) for key, value in _push_payload(outcome).items()
    }
    duration = f"{duration_ms / 1000:.1f} 秒"
    payload["duration"] = duration
    try:
        async with SessionLocal() as db:
            module = await db.get(Module, module_id)
            if module is None:
                return
            from .module_groups import execution_group_for_module

            if await execution_group_for_module(db, module_id) is not None:
                return
            push_unified = bool(module.push_unified)
            push_independent = bool(module.push_independent)
            legacy_enabled = bool(module.push_enabled)
        if trigger == TRIGGER_TEST:
            payload["result"] = f"[测试推送] {payload['result']}"
            payload["summary"] = f"[测试推送] {payload['summary']}"
            payload["details"] = f"[测试推送]\n{payload['details']}"
            await send_independent_module(module_id, **payload, trigger=trigger)
            return
        if push_unified:
            if push_independent:
                logger.info("模块 %s 同时开启两种推送，统一推送优先", module_id)
            return
        if push_independent or legacy_enabled:
            result = await send_independent_module(
                module_id, **payload, trigger=trigger
            )
            if result.get("sent"):
                logger.info("独立推送已发送（模块 %s）", module_id)
            elif result.get("reason"):
                logger.debug("未发送独立推送：%s", result["reason"])
    except Exception:
        logger.exception("发送执行结果推送失败（模块 %s）", module_id)


def _register_retry(module_id: int, due: datetime) -> None:
    from .scheduler import scheduler_service

    try:
        scheduler_service.schedule_retry(module_id, due)
    except Exception:
        # Recovery uses the committed timestamp and one stable job ID.
        logger.exception("注册超时重试失败，等待调度恢复（模块 %s）", module_id)


async def _recover_unconfirmed_attempt(
    module_id: int, log_id: int, module_key: str, started_at: datetime,
    finished_at: datetime, duration_ms: int, retry: RetryAttempt | None,
    *, launch: _StartedExecution | None = None,
) -> None:
    """Check the actual commit outcome before touching a claim or an execution."""
    try:
        async with SessionLocal() as db:
            log = await db.get(ExecutionLog, log_id)
            module = await db.get(Module, module_id)
            if not _matches_attempt(log, module, module_id, module_key, started_at):
                # COMMIT may have succeeded even if its acknowledgement was lost.
                return
            assert log is not None and module is not None
            if retry is not None and log.retry_group_id != retry.group_id:
                return
            if launch is not None and (
                launch.taken or launch.identity != ModuleIdentity.of(module)
                or log.trigger != launch.trigger or module.last_status != STATUS_RUNNING
            ):
                return
            log.status = module.last_status = STATUS_FAILED
            log.message = module.last_message = (
                "执行启动中断，任务未接管" if launch is not None else "执行结果保存失败，未确认业务结果"
            )
            log.finished_at = finished_at
            log.duration_ms = duration_ms
            due = await restore_claimed_retry(db, module, log, finished_at, attempt=retry)
            await db.commit()
        if due is not None:
            _register_retry(module_id, due)
    except Exception:
        logger.exception("恢复未确认的执行记录失败（log_id=%s）", log_id)
    finally:
        hub.abort(log_id)


async def _complete_attempt(
    module_id: int,
    log_id: int,
    started_at: datetime,
    trigger: str,
    outcome: ExecutionOutcome,
    capture: OutputCapture,
    duration_ms: int,
    suppress_push: bool,
    retry: RetryAttempt | None,
    *,
    module_key: str, cycle_id: str | None = None,
) -> bool:
    finished_at = utcnow()
    cycle_id = retry.cycle_id if retry else cycle_id or started_at.astimezone(settings.timezone_info).date().isoformat()
    cancelled = outcome.cancelled
    try:
        due = await _finalize(
            log_id=log_id,
            module_id=module_id,
            status=outcome.status,
            message=outcome.message,
            output=redact_text(capture.getvalue()) if capture.ring_failed else "",
            finished_at=finished_at,
            duration_ms=duration_ms,
            outcome=outcome,
            retry=retry,
            notify=not suppress_push and trigger != TRIGGER_MANUAL,
            cycle_id=cycle_id,
            expected_key=module_key,
            expected_start=started_at,
        )
    except ExecutionRejectedError:
        hub.abort(log_id)
        logger.warning("忽略已失效的执行结果（log_id=%s）", log_id)
        raise
    except (Exception, asyncio.CancelledError) as exc:
        logger.exception("未确认执行结果提交（log_id=%s）", log_id)
        await _recover_unconfirmed_attempt(
            module_id, log_id, module_key, started_at, finished_at, duration_ms, retry,
        )
        if isinstance(exc, asyncio.CancelledError) or cancelled:
            raise asyncio.CancelledError from exc
        raise ExecutionError("执行结果提交未确认") from exc
    _active_runs.discard(module_id)
    if due is not None:
        _register_retry(module_id, due)
        capture.writeline(f"下次超时重试：{due.astimezone(settings.timezone_info):%Y-%m-%d %H:%M:%S}")
    try:
        hub.finish(log_id, outcome.status, redact_text(outcome.message), duration_ms)
        if not cancelled and not suppress_push:
            if due is not None:
                await _record_unified_completion(
                    module_id, outcome, trigger, cycle_id=cycle_id, retry_pending=True,
                )
            else:
                await _send_execution_notification(
                    module_id, outcome, duration_ms, trigger, cycle_id=cycle_id,
                )
    finally:
        if retry and due is None:
            try:
                await finish_retry(module_id, retry)
            except Exception:
                logger.exception("清理重试记录失败（log_id=%s）", log_id)
    return cancelled


async def _execute(
    module_id: int,
    log_id: int,
    started_at: datetime,
    trigger: str,
    module_key: str = "unknown",
    *,
    suppress_push: bool = False,
    retry: RetryAttempt | None = None,
    cycle_id: str | None = None,
) -> CommittedExecution:
    capture = OutputCapture(hub, log_id, settings.log_max_chars, module_key)
    started_perf = time.perf_counter()
    outcome = ExecutionOutcome(STATUS_FAILED, "执行异常终止")
    try:
        outcome = await _perform(module_id, trigger, capture, retry)
    except asyncio.CancelledError:
        outcome = ExecutionOutcome(STATUS_FAILED, "执行被取消（服务正在关闭）", True)
        capture.writeline(f"\n[错误] {outcome.message}")
    except Exception as exc:
        outcome = ExecutionOutcome(STATUS_FAILED, f"{type(exc).__name__}: {exc}")
        capture.writeline("\n[异常] 执行器发生未处理错误：")
        capture.writeline(traceback.format_exc())
    finally:
        duration_ms = int((time.perf_counter() - started_perf) * 1000)
        capture.writeline("\n" + "-" * 68)
        capture.writeline(
            f"结束时间：{datetime.now(settings.timezone_info):%Y-%m-%d %H:%M:%S}  ·  用时 {duration_ms} ms"
        )
        cancelled = await _complete_attempt(
            module_id, log_id, started_at, trigger, outcome, capture, duration_ms,
            suppress_push, retry, module_key=module_key, cycle_id=cycle_id,
        )
    if cancelled:
        raise asyncio.CancelledError
    return CommittedExecution(log_id, outcome.status)


def _matches_attempt(
    log: ExecutionLog | None, module: Module | None, module_id: int, key: str, started: datetime | None,
) -> bool:
    return (
        started is not None and log is not None and module is not None
        and log.status == STATUS_RUNNING
        and log.module_id == module.id == module_id
        and log.module_key == module.key == key
        and log.started_at == module.last_run_at == started
    )


async def _finalize(
    log_id: int,
    module_id: int,
    status: str,
    message: str,
    output: str,
    finished_at: datetime,
    duration_ms: int,
    *,
    outcome: ExecutionOutcome | None = None,
    retry: RetryAttempt | None = None,
    notify: bool = False,
    cycle_id: str | None = None,
    expected_key: str | None = None,
    expected_start: datetime | None = None,
) -> datetime | None:
    async with SessionLocal() as db:
        log = await db.get(ExecutionLog, log_id)
        module = await db.get(Module, module_id)
        # Legacy direct callers may close an orphan log. They must not
        # update a different installation or queue a retry against it.
        if expected_key is None:
            if log is None or log.module_id != module_id or log.status != STATUS_RUNNING:
                return None
            if not _matches_attempt(log, module, module_id, log.module_key, log.started_at):
                module = None
        elif not _matches_attempt(log, module, module_id, expected_key, expected_start):
            raise ExecutionRejectedError("执行记录与原模块不匹配")
        assert log is not None
        if retry is not None and log.retry_group_id != retry.group_id:
            raise ExecutionRejectedError("执行记录与原重试链不匹配")
        due: datetime | None = None
        log.status = status
        log.message = redact_text(message)
        # TD-19b: execution_logs.output has been removed; output lives
        # only in ring_logs. A non-empty output means ring persistence
        # failed; keep a visible warning instead of silently losing it.
        if output:
            log.message = redact_text(
                f"{message or ''}\n[警告] 日志存储失败，完整输出可能缺失"
            ).strip()
            logger.error("执行日志 ring 写入失败，输出未落库 log_id=%s", log_id)
        log.finished_at = finished_at
        log.duration_ms = duration_ms
        if retry is not None:
            try:
                await clear_recovered_timeouts(db, log)
            except Exception:
                logger.exception("未能清理本轮超时日志（log_id=%s）", log_id)
        if module is not None:
            module.last_status = status
            module.last_message = redact_text((message or "")[:2000])
            if (
                log.trigger != TRIGGER_TEST
                and outcome is not None and not outcome.cancelled
                and status == STATUS_FAILED and any(item.retryable for item in outcome.account_results)
            ):
                due = await store_next_retry(
                    db, module, log, finished_at,
                    [item.for_retry() for item in outcome.account_results],
                    attempt=retry, notify=notify, cycle_id=cycle_id,
                )
        await db.commit()
        return due
