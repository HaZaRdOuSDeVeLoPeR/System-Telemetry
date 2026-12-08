# Contributing

Thanks for considering a contribution. System Telemetry is Linux-only and aims
to remain distribution-independent; avoid distribution-specific package-manager
commands or filesystem assumptions in runtime code.

## Development checks

```sh
python3 -m compileall -q telemetry.py collectors tests
python3 telemetry.py --config installables/configs/telemetry-config.json --check-config
python3 -m unittest discover -s tests -v
```

## Collector conventions

- Register every collector in `collectors/registry.py` and define its complete
  output metric set in `OUTPUTS`.
- Return `{metric_id: {"value": value, "unit": unit}}`.
- Treat unavailable hardware/fields as unavailable (`None` or a clear collector
  failure); never silently report missing values as zero.
- Keep collectors bounded by the supplied `timeout_ms`.
- Do not write to the cache from collectors. The scheduler owns persistence.
- Avoid collecting or publishing secrets, credentials, or unnecessary personal data.

Please include tests and update the README and CHANGELOG when behavior or metrics
change.
