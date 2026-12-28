"""Hot imports must stay local to the account and off the asyncio thread."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, Mock

import pytest

from app import module_loader as loader
from app.config import settings
from app.models import Module
from app.services import execution
from app.timeutils import utcnow


@pytest.fixture
def directory(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "modules_dir", tmp_path)
    (tmp_path / "mapped").mkdir()
    return tmp_path / "mapped"


async def run_account(*, timeout=2, deadline=None):
    return await execution._run_one_account(
        module_key="api-key", module_directory="mapped", index=1, total=1,
        account={"params": {}}, capture=Mock(), timeout=timeout, deadline=deadline,
    )


async def test_slow_import_and_config_keep_event_loop_responsive(directory, monkeypatch):
    (directory / "main.py").write_text(
        "import time\ntime.sleep(0.12)\ndef run(params): return {'success': True}\n"
    )
    (directory / "config.json").write_text('{"name":"demo"}')
    main_thread = threading.get_ident()
    parse = execution.parse_config_file
    physical = execution.get_module_physical_path
    threads: list[int] = []

    def read_config(path):
        threads.append(threading.get_ident())
        time.sleep(0.12)
        return parse(path)

    def resolve(module):
        threads.append(threading.get_ident())
        return physical(module)

    monkeypatch.setattr(execution, "get_module_physical_path", resolve)
    monkeypatch.setattr(execution, "parse_config_file", read_config)
    module = Module(key="api-key", name="Demo", directory_name="mapped")
    monkeypatch.setattr(execution, "_load_execution_module", AsyncMock(return_value=(module, None)))
    monkeypatch.setattr(execution, "_load_accounts", Mock(return_value=[{"params": {}, "display": "A"}]))
    task = asyncio.create_task(execution._perform(1, "manual", Mock(), None))
    beats = 0
    while not task.done():
        await asyncio.sleep(0.01)
        beats += 1
    assert (await task).status == "success"
    assert beats >= 15
    assert len(threads) == 2 and main_thread not in threads


async def test_absent_live_config_is_still_an_error(directory, monkeypatch):
    module = Module(key="api-key", name="Demo", directory_name="mapped")
    monkeypatch.setattr(execution, "_load_execution_module", AsyncMock(return_value=(module, None)))
    outcome = await execution._perform(1, "schedule", Mock(), None)
    assert outcome.status == "failed" and "config.json" in outcome.message


async def test_sibling_packages_do_not_replace_global_imports(directory, monkeypatch):
    shared = ModuleType("batch4_shared")
    monkeypatch.setitem(sys.modules, "batch4_shared", shared)
    old_path = list(sys.path)
    for key in ("mapped", "other"):
        root = directory.parent / key
        root.mkdir(exist_ok=True)
        (root / "sub").mkdir()
        (root / "sub/__init__.py").write_text("from .nested import value\n")
        (root / "sub/nested.py").write_text("from batch4_shared import value\n")
        (root / "batch4_shared.py").write_text(f"value = {key!r}\n")
        (root / "main.py").write_text(
            "import sub.nested\nfrom . import batch4_shared\n"
            "def run(params): return (sub.nested.value, batch4_shared.value)\n"
        )
    a, b = await asyncio.gather(loader.load_runner_async("api-key", "mapped"), loader.load_runner_async("other"))
    try:
        assert a.run({}) == ("mapped", "mapped")
        assert b.run({}) == ("other", "other")
        assert sys.modules["batch4_shared"] is shared and "sub.nested" not in sys.modules
    finally:
        loader.unload_runner(a)
        loader.unload_runner(b)
    assert old_path == sys.path


@pytest.mark.parametrize("stop", ["timeout", "cancel", "deadline", "error"])
async def test_abandoned_import_cannot_run_or_leak(directory: Path, monkeypatch, stop):
    main = directory / "main.py"
    main.write_text(
        "from . import local\nimport batch4_probe\n"
        "batch4_probe.entered.set()\nbatch4_probe.release.wait(2)\n"
        + ("raise RuntimeError('import failed')\n" if stop == "error" else "")
        + "def run(params): batch4_probe.invoked(); return {'success': True}\n"
    )
    (directory / "local.py").write_text("pass\n")
    probe = Mock(entered=threading.Event(), release=threading.Event())
    monkeypatch.setitem(sys.modules, "batch4_probe", probe)
    before = set(sys.modules)
    old_path, old_finders = list(sys.path), list(sys.meta_path)
    deadline = utcnow() + timedelta(milliseconds=120) if stop == "deadline" else None
    task = asyncio.create_task(run_account(timeout=0.12 if stop == "timeout" else 3, deadline=deadline))
    try:
        assert await asyncio.to_thread(probe.entered.wait, 1)
        assert sys.path == old_path
        if stop == "cancel":
            task.cancel()
        elif stop == "error":
            probe.release.set()
        result, cancelled = await asyncio.wait_for(task, 1)
        assert not result.success and not result.retryable
        assert cancelled is (stop == "cancel")
        assert result.deadline_reached is (stop == "deadline")
        if stop == "error":
            assert "import failed" in result.error
        if stop == "timeout":
            assert "账号执行超时" in result.message
    finally:
        probe.release.set()
    async with asyncio.timeout(2):
        while any(k.startswith("_checkin_pkg_") for k in set(sys.modules) - before):
            await asyncio.sleep(0.01)
    assert sys.path == old_path and sys.meta_path == old_finders
    probe.invoked.assert_not_called()


async def test_deadline_rechecked_after_loader_returns(monkeypatch):
    now = utcnow()
    deadline = now + timedelta(minutes=1)
    runner = Mock(run=AsyncMock(return_value={"success": True}))

    def load(*_args):
        monkeypatch.setattr(execution, "utcnow", lambda: deadline)
        return runner

    monkeypatch.setattr(loader, "load_runner", load)
    unload = Mock()
    monkeypatch.setattr(execution, "unload_runner", unload)
    result, _ = await run_account(deadline=deadline)
    assert not result.success and result.deadline_reached
    runner.run.assert_not_awaited()
    unload.assert_called_once_with(runner)
