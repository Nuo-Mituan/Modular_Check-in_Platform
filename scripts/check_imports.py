#!/usr/bin/env python3
"""Lightweight architecture guard (no external import-linter dependency)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
violations: list[str] = []

for path in (ROOT / "backend/app/services").rglob("*.py"):
    text = path.read_text(encoding="utf-8")
    if "from ..routers" in text or "import ..routers" in text:
        violations.append(f"{path}: services must not import routers")
for path in (ROOT / "backend/app/models.py",):
    text = path.read_text(encoding="utf-8")
    if "from .services" in text or "from .routers" in text:
        violations.append(f"{path}: models must not import services/routers")
registry = (ROOT / "backend/app/push_drivers/registry.py").read_text(encoding="utf-8")
if "from ..services.push" in registry:
    violations.append("push_drivers.registry: reverse dependency on services.push")
if violations:
    print("\n".join(violations), file=sys.stderr)
    raise SystemExit(1)
print("import architecture OK")
