"""Small typed contracts shared by core services."""

from __future__ import annotations

from datetime import datetime
from typing import NotRequired, TypedDict


class SessionPayload(TypedDict):
    uid: int
    sid: str
    iat: int
    jti: str


class RingLogEntry(TypedDict):
    seq: int
    level: str
    text: str
    created_at: str


class RingScopeEntry(RingLogEntry):
    byte_size: int


class PushSendResult(TypedDict, total=False):
    sent: bool
    channel: str
    reason: str
    error: str
    response: str
    http_status: int


class PushConfigData(TypedDict):
    config_revision: NotRequired[str]
    channel: str
    config: dict[str, str]
    title_template: str
    body_template: str
    updated_at: datetime | None


class ChromeSyncData(TypedDict):
    supported: bool
    enabled: bool
    chrome_version: int | None


class RetryAccount(TypedDict):
    account_id: str
    success: bool
    message: str
    error: str
    duration_ms: int
    retryable: bool
