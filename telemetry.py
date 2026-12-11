#!/usr/bin/env python3
from __future__ import annotations
import argparse
import logging
from pathlib import Path
from core.config import load_configuration
from core.scheduler import run_service
import collectors  # noqa: F401

ROOT = Path(__file__).resolve().parent

def main() -> int:
    parser = argparse.ArgumentParser(description="System-wide Linux hardware telemetry service")
    parser.add_argument("--config-dir", type=Path, default=ROOT / "config")
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--list-collectors", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.list_collectors:
        from core.registry import registered_collectors
        print("\n".join(registered_collectors()))
        return 0
    if args.check_config:
        _, jobs = load_configuration(args.config_dir)
        print(f"Configuration valid: {len(jobs)} enabled jobs")
        return 0
    return run_service(ROOT, args.config_dir)

if __name__ == "__main__":
    raise SystemExit(main())
