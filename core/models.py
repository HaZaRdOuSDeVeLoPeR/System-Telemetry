from __future__ import annotations
from dataclasses import dataclass
from typing import Any

@dataclass(frozen=True)
class Metric:
    value: int | float | str | bool | dict[str, Any] | list[Any] | None
    unit: str = ""
    source: str = ""

@dataclass(frozen=True)
class JobSpec:
    device: str
    name: str
    collector: str
    interval_ms: int
    timeout_ms: int
    enabled: bool = True
    execution: str = "thread"
    priority: int = 50
    settings: dict[str, Any] | Any = None
