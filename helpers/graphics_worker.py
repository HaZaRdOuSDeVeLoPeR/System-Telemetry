"""One-shot subprocess entry point for graphics capability discovery."""
from __future__ import annotations

import json
import sys
import traceback


def main() -> int:
    try:
        settings = json.load(sys.stdin)
        if not isinstance(settings, dict):
            raise TypeError('graphics worker input must be a JSON object')

        # Import the graphics collector only inside this disposable process.
        from collectors.graphics import collect_static

        result = collect_static(settings)
        if not isinstance(result, dict):
            raise TypeError('graphics collector must return a metric dictionary')
        json.dump(result, sys.stdout, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        sys.stdout.write('\n')
        return 0
    except BaseException:
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
