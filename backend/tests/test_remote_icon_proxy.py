from __future__ import annotations

import asyncio
import ipaddress
import time

import pytest

from app.services import module_remote_icon as icon
from app.services.module_remote_icon import (
    RemoteIconError,
    _denied,
    _purge_negative,
    _sniff,
    get_remote_icon,
)


@pytest.mark.parametrize(
    "address,denied",
    [
        ("169.254.169.254", True),
        ("127.0.0.1", True),
        ("::1", True),
        ("fe80::1", True),
        ("0.0.0.0", True),
        ("::", True),
        ("10.0.0.1", False),
        ("192.168.1.1", False),
        ("8.8.8.8", False),
    ],
)
def test_denied_matrix(address: str, denied: bool) -> None:
    assert _denied(ipaddress.ip_address(address)) is denied


def test_sniff_and_alias() -> None:
    assert _sniff(b"\x89PNG\r\n\x1a\n" + b"x" * 8) == "image/png"
    assert _sniff(b"\xff\xd8\xff" + b"x" * 8) == "image/jpeg"
    assert _sniff(b"GIF89a" + b"x" * 8) == "image/gif"
    assert _sniff(b"RIFF0000WEBP" + b"x") == "image/webp"
    assert icon.CONTENT_TYPE_ALIASES["image/jpg"] == "image/jpeg"
    assert _sniff(b"<svg>") == "image/svg+xml"
    assert _sniff(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>') == "image/svg+xml"


@pytest.mark.asyncio
async def test_cache_key_includes_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    async def fake(url: str) -> tuple[bytes, str, str]:
        calls.append(url)
        return b"png", "image/png", url
    monkeypatch.setattr(icon, "_fetch", fake)
    icon._CACHE.clear()
    icon._NEGATIVE.clear()
    assert (await get_remote_icon(1, "https://a/icon.png"))[2] == "https://a/icon.png"
    assert (await get_remote_icon(1, "https://a/other.png"))[2] == "https://a/other.png"
    assert calls == ["https://a/icon.png", "https://a/other.png"]


@pytest.mark.asyncio
async def test_negative_cache_expiry_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    async def fail(_: str) -> tuple[bytes, str, str]:
        nonlocal calls
        calls += 1
        raise RemoteIconError()
    monkeypatch.setattr(icon, "_fetch", fail)
    icon._CACHE.clear(); icon._NEGATIVE.clear(); icon._INFLIGHT.clear()
    with pytest.raises(RemoteIconError):
        await get_remote_icon(2, "https://dead/icon.png")
    with pytest.raises(RemoteIconError):
        await get_remote_icon(2, "https://dead/icon.png")
    assert calls == 1
    key = (2, "https://dead/icon.png")
    icon._NEGATIVE[key] = time.monotonic() - 1
    with pytest.raises(RemoteIconError):
        await get_remote_icon(2, "https://dead/icon.png")
    assert calls == 2
    now = time.monotonic()
    icon._NEGATIVE.update({(i, f"u{i}"): now - 1 for i in range(300)})
    _purge_negative(now)
    assert len(icon._NEGATIVE) <= icon.NEGATIVE_MAX


@pytest.mark.asyncio
async def test_inflight_dedupe(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    gate = asyncio.Event()
    async def slow(url: str) -> tuple[bytes, str, str]:
        nonlocal calls
        calls += 1
        await gate.wait()
        return b"png", "image/png", url
    monkeypatch.setattr(icon, "_fetch", slow)
    icon._CACHE.clear(); icon._NEGATIVE.clear(); icon._INFLIGHT.clear()
    first = asyncio.create_task(get_remote_icon(3, "https://same/icon.png"))
    await asyncio.sleep(0)
    second = asyncio.create_task(get_remote_icon(3, "https://same/icon.png"))
    gate.set()
    await asyncio.gather(first, second)
    assert calls == 1


@pytest.mark.asyncio
async def test_https_resolved_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolved(host: str, port: int):
        return [ipaddress.ip_address("169.254.169.254")]
    monkeypatch.setattr(icon, "_resolve", resolved)
    with pytest.raises(RemoteIconError):
        await icon._validate_target("https://evil.example/icon.png")


@pytest.mark.asyncio
async def test_https_resolved_rfc1918_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolved(host: str, port: int):
        return [ipaddress.ip_address("10.0.0.1")]
    monkeypatch.setattr(icon, "_resolve", resolved)
    await icon._validate_target("https://internal.example/icon.png")


@pytest.mark.asyncio
async def test_negative_cache_includes_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    async def fail(url: str) -> tuple[bytes, str, str]:
        calls.append(url)
        raise RemoteIconError()
    monkeypatch.setattr(icon, "_fetch", fail)
    icon._CACHE.clear(); icon._NEGATIVE.clear(); icon._INFLIGHT.clear()
    for url in ("https://dead/a.png", "https://dead/b.png"):
        with pytest.raises(RemoteIconError):
            await get_remote_icon(4, url)
    assert calls == ["https://dead/a.png", "https://dead/b.png"]


@pytest.mark.asyncio
async def test_inflight_key_includes_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    gate = asyncio.Event()
    async def slow(url: str) -> tuple[bytes, str, str]:
        calls.append(url)
        await gate.wait()
        return b"png", "image/png", url
    monkeypatch.setattr(icon, "_fetch", slow)
    icon._CACHE.clear(); icon._NEGATIVE.clear(); icon._INFLIGHT.clear()
    first = asyncio.create_task(get_remote_icon(5, "https://same/a.png"))
    second = asyncio.create_task(get_remote_icon(5, "https://same/b.png"))
    await asyncio.sleep(0); gate.set()
    await asyncio.gather(first, second)
    assert calls == ["https://same/a.png", "https://same/b.png"]


@pytest.mark.asyncio
async def test_redirect_limit_is_explicit_502(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        def __init__(self) -> None:
            self.status_code = 302
            self.headers = {"location": "/next.png"}
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aiter_bytes(self):
            if False:
                yield b""
    class Client:
        def __init__(self, *args, **kwargs) -> None: pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        def stream(self, *args, **kwargs): return Response()
    async def ok(_: str) -> None: return None
    monkeypatch.setattr(icon, "_validate_target", ok)
    monkeypatch.setattr(icon.httpx, "AsyncClient", Client)
    with pytest.raises(RemoteIconError) as exc:
        await icon._fetch("https://example.com/start.png")
    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_fetch_rasterizes_remote_svg_to_png(monkeypatch) -> None:
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16">'
        b'<rect width="16" height="16" fill="red"/></svg>'
    )

    class Response:
        status_code = 200
        headers = {"content-type": "image/svg+xml; charset=utf-8"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield svg

    class Client:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return Response()

    async def ok(_: str) -> None:
        return None

    monkeypatch.setattr(icon, "_validate_target", ok)
    monkeypatch.setattr(icon.httpx, "AsyncClient", Client)
    data, content_type, digest = await icon._fetch("https://example.com/icon.svg")
    assert content_type == "image/png"
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(digest) == 64


@pytest.mark.asyncio
async def test_fetch_rejects_dangerous_remote_svg(monkeypatch) -> None:
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'

    class Response:
        status_code = 200
        headers = {"content-type": "image/svg+xml"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield svg

    class Client:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return Response()

    async def ok(_: str) -> None:
        return None

    monkeypatch.setattr(icon, "_validate_target", ok)
    monkeypatch.setattr(icon.httpx, "AsyncClient", Client)
    with pytest.raises(RemoteIconError) as exc:
        await icon._fetch("https://example.com/icon.svg")
    assert exc.value.status_code == 415


@pytest.mark.asyncio
async def test_cancel_one_icon_waiter_does_not_cancel_download(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    key = (410, "https://same/icon.png")
    calls = 0

    async def fetch(url):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return b"data", "image/png", "hash"

    monkeypatch.setattr(icon, "_fetch", fetch)
    first, second = [asyncio.create_task(get_remote_icon(*key)) for _ in range(2)]
    await asyncio.wait_for(started.wait(), 2)
    first.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await first
        assert key in icon._INFLIGHT and not second.done()
    finally:
        release.set()
        await asyncio.gather(second, return_exceptions=True)
    assert second.result() == (b"data", "image/png", "hash")
    assert key not in icon._INFLIGHT
    assert await get_remote_icon(*key) == second.result()
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_download_finishes_after_all_icon_waiters_leave(monkeypatch, fail):
    import gc

    key = (411 + int(fail), "https://same/icon.png")
    started, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0
    loop = asyncio.get_running_loop()
    unhandled = []
    original = loop.get_exception_handler()

    async def fetch(url):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        if fail:
            raise RemoteIconError()
        return b"data", "image/png", "hash"

    monkeypatch.setattr(icon, "_fetch", fetch)
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        waiters = [asyncio.create_task(get_remote_icon(*key)) for _ in range(2)]
        await asyncio.wait_for(started.wait(), 2)
        icon._INFLIGHT[key].add_done_callback(lambda _: done.set())
        for waiter in waiters:
            waiter.cancel()
        assert all(isinstance(r, asyncio.CancelledError)
                   for r in await asyncio.gather(*waiters, return_exceptions=True))
        assert key in icon._INFLIGHT
        release.set()
        await asyncio.wait_for(done.wait(), 2)
        await asyncio.sleep(0)
        assert key not in icon._INFLIGHT
        if fail:
            assert key in icon._NEGATIVE
            with pytest.raises(RemoteIconError):
                await get_remote_icon(*key)
        else:
            assert await get_remote_icon(*key) == (b"data", "image/png", "hash")
        assert calls == 1
        await asyncio.to_thread(gc.collect)
        assert not unhandled
    finally:
        release.set()
        loop.set_exception_handler(original)


@pytest.mark.asyncio
async def test_old_download_cannot_remove_or_cache_over_replacement(monkeypatch):
    key = (413, "https://same/icon.png")
    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(url):
        started.set()
        await release.wait()
        return b"old", "image/png", "hash"

    monkeypatch.setattr(icon, "_fetch", fetch)
    waiter = asyncio.create_task(get_remote_icon(*key))
    await asyncio.wait_for(started.wait(), 2)
    replacement = asyncio.create_task(asyncio.sleep(0, result=(b"new", "image/png", "new")))
    icon._INFLIGHT[key] = replacement
    try:
        release.set()
        await waiter
        assert icon._INFLIGHT.get(key) is replacement
        assert key not in icon._CACHE and key not in icon._NEGATIVE
    finally:
        await replacement
        icon._INFLIGHT.pop(key, None)
