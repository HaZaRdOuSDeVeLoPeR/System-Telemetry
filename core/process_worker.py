from __future__ import annotations
import json
import sys
from pathlib import Path

# Importing collectors registers the built-in functions.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collectors  # noqa: F401
from core.registry import get_collector
from core.models import Metric

def main() -> int:
    request = json.load(sys.stdin)
    result = get_collector(request["collector"])(request["settings"])
    payload = {name: {"value": metric.value, "unit": metric.unit, "source": metric.source} for name, metric in result.items()}
    json.dump(payload, sys.stdout, allow_nan=False, separators=(",", ":"))
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"collector subprocess failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
