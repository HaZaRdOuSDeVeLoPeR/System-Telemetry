from __future__ import annotations
from collections.abc import Callable
from typing import Any
from .models import Metric

CollectorFunction = Callable[[dict[str, Any]], dict[str, Metric]]
_REGISTRY: dict[str, CollectorFunction] = {}

def register(name: str):
    def decorator(function: CollectorFunction):
        if name in _REGISTRY:
            raise RuntimeError(f"duplicate collector registration: {name}")
        _REGISTRY[name] = function
        return function
    return decorator

def get_collector(name: str) -> CollectorFunction:
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise KeyError(f"unknown collector function: {name}") from exc

def registered_collectors() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))
