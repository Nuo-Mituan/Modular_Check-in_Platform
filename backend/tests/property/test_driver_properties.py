"""Driver operations cannot change the active version on publication failure."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st

from app.push_drivers.base import DriverLoadError, DriverValidationError
from app.push_drivers.registry import DriverRegistry


@settings(deadline=None, max_examples=18)
@given(steps=st.lists(st.tuples(st.booleans(), st.booleans()), min_size=1, max_size=6))
@pytest.mark.property
def test_active_driver_consistency(steps):
    """ADR-INVARIANT: push-driver-publication"""
    with TemporaryDirectory() as folder:
        registry = DriverRegistry()
        registry._root = Path(folder)
        def install(version):
            source = f'async def send(config, title, body):\n    return {{"sent": True, "response": "{version}"}}'
            return registry.install(source.encode(), key="drv", version=version, filename="drv.py")

        current = install("0").version
        for n, (rollback, fail) in enumerate(steps, 1):
            old = registry._versions("drv")
            version = old[-1] if rollback else str(n)
            with patch.object(registry, "_write_active", wraps=registry._write_active,
                              side_effect=DriverLoadError("io") if fail else None):
                action = (lambda: registry.rollback("drv", version)) if rollback else lambda: install(version)
                if fail:
                    with pytest.raises(DriverLoadError):
                        action()
                    assert old == registry._versions("drv")
                else:
                    current = action().version
            assert registry._active_version("drv") == registry._records["drv"].version == current
            assert asyncio.run(registry.send("drv", {}, "s", "b"))["response"] == current
            with pytest.raises(DriverValidationError):
                install(current)
            assert registry._active_version("drv") == current


@settings(max_examples=50)
@given(
    sent=st.one_of(st.booleans(), st.none(), st.integers(), st.sampled_from(["false", "true", ""])),
    channel=st.sampled_from(["own", "other", "", None]),
    payload=st.one_of(st.binary(), st.text(), st.dictionaries(st.text(), st.integers())),
)
@pytest.mark.property
def test_driver_receipt_contract(sent, channel, payload):
    """ADR-INVARIANT: driver-receipt-contract"""
    from app.config import settings as config
    from app.push_drivers.receipt import normalize_receipt

    raw = {"channel": channel, "sent": sent, "response": payload, "extra": object()}
    reply = normalize_receipt("own", raw)
    assert reply["sent"] is (sent is True and channel == "own")
    assert reply["channel"] == "own" and "extra" not in reply
    assert len(reply.get("response", "")) <= config.push_response_max_chars
    assert normalize_receipt("own", {"sent": True})["sent"] is True
    assert normalize_receipt("own", {})["sent"] is False
