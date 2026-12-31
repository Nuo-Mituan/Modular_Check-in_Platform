"""Convert driver output to a small, serializable delivery receipt."""

from __future__ import annotations

import json
from collections.abc import Mapping

from ..config import settings
from ..contracts import PushSendResult
from ..services.redaction import redact_text


def _text(value: object) -> str | None:
    if value is None:
        return None
    try:
        if isinstance(value, (bytes, bytearray)):
            text = value.decode("utf-8", errors="replace")
        elif isinstance(value, str):
            text = value
        else:
            text = json.dumps(value, ensure_ascii=False)
        # Keep the result valid for UTF-8 responses and PostgreSQL text columns.
        text = text.replace("\x00", "�").encode("utf-8", "replace").decode("utf-8")
        return redact_text(text)[:settings.push_response_max_chars]
    except Exception:
        # A malformed optional field must not undo a confirmed delivery.
        return None


def normalize_receipt(channel: str, raw: object) -> PushSendResult:
    if not isinstance(raw, Mapping) or type(raw.get("sent")) is not bool:
        return {"channel": channel, "sent": False, "error": "发送回执缺少布尔值 sent"}
    if "channel" in raw and (not isinstance(raw["channel"], str) or raw["channel"] != channel):
        return {"channel": channel, "sent": False, "error": "发送回执渠道与原渠道不符"}
    result: PushSendResult = {"channel": channel, "sent": raw["sent"]}
    status = raw.get("http_status")
    if type(status) is int and 100 <= status <= 599:
        result["http_status"] = status
    response = _text(raw.get("response"))
    if response is not None:
        result["response"] = response
    if not result["sent"]:
        if error := _text(raw.get("error")):
            result["error"] = error
        if reason := _text(raw.get("reason")):
            result["reason"] = reason
    return result
