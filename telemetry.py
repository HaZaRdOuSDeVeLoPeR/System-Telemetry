#!/usr/bin/env python3
"""Job-centric Linux telemetry collector using a bounded thread pool."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from helpers.registry import (
    FUNCTIONS, INTERVAL_CLASSES, OUTPUTS, OPTIONAL_OUTPUTS,
    DYNAMIC_OUTPUTS
)

VERSION = '2.7.0'
CONFIG_VERSION = 4
CACHE_SCHEMA_VERSION = 2
DEFAULT_CONFIG = Path('/etc/system-telemetry/telemetry-config.json')
STOP = False
def stamp(epoch=None):
    d = datetime.fromtimestamp(epoch if epoch is not None else time.time(), tz=timezone.utc)
    return d.astimezone().isoformat(timespec='milliseconds')


def path_expand(s):
    return Path(os.path.expandvars(os.path.expanduser(s)))


def interval_delay_seconds(interval_ms):
    """Convert an unbounded positive millisecond interval without integer overflow."""
    try:
        return interval_ms / 1000.0
    except OverflowError:
        return float('inf')


def validate_config(c):
    if not isinstance(c, dict) or type(c.get('version')) is not int or c.get('version') != CONFIG_VERSION:
        raise ValueError('unsupported configuration version')
    g, jobs = c.get('global'), c.get('jobs')
    if not isinstance(g, dict) or not isinstance(jobs, dict) or not jobs:
        raise ValueError("'global' must be an object and 'jobs' must be a non-empty object")
    if 'nvme_devices' in g:
        devices = g['nvme_devices']
        if (not isinstance(devices, list) or not devices
                or any(not isinstance(x, str) or not x.strip() for x in devices)
                or len(devices) != len(set(devices))):
            raise ValueError('global.nvme_devices must be a non-empty array of unique device paths')
    cpu_sensors = g.get('cpu_sensors', {})
    if not isinstance(cpu_sensors, dict):
        raise ValueError('global.cpu_sensors must be an object')
    from collectors.cpu import SENSOR_METRICS
    unknown_cpu_sensors = set(cpu_sensors) - set(SENSOR_METRICS)
    if unknown_cpu_sensors:
        raise ValueError(f'global.cpu_sensors contains unsupported metric aliases: {sorted(unknown_cpu_sensors)}')
    for alias, sensor_config in cpu_sensors.items():
        if alias == 'power':
            if not isinstance(sensor_config, dict):
                raise ValueError('global.cpu_sensors.power must be an object with sensor, sensor-type, and unit')
            if set(sensor_config) != {'sensor', 'sensor-type', 'unit'}:
                raise ValueError('global.cpu_sensors.power must contain exactly sensor, sensor-type, and unit')
            if not isinstance(sensor_config['sensor'], str) or not sensor_config['sensor'].strip():
                raise ValueError('global.cpu_sensors.power.sensor must be a non-empty sensor identifier')
            from collectors.cpu import ENERGY_TO_JOULES, POWER_TO_WATTS
            sensor_type = sensor_config['sensor-type']
            unit = sensor_config['unit']
            if sensor_type not in ('energy', 'wattage'):
                raise ValueError("global.cpu_sensors.power.sensor-type must be 'energy' or 'wattage'")
            allowed_units = ENERGY_TO_JOULES if sensor_type == 'energy' else POWER_TO_WATTS
            if not isinstance(unit, str) or unit not in allowed_units:
                raise ValueError(f'global.cpu_sensors.power.unit must be one of {sorted(allowed_units)} for {sensor_type}')
        elif not isinstance(sensor_config, str) or not sensor_config.strip():
            raise ValueError(f'global.cpu_sensors.{alias} must be a non-empty sensor identifier')

    gpu_sensors = g.get('gpu_sensors', {})
    if not isinstance(gpu_sensors, dict):
        raise ValueError('global.gpu_sensors must be an object')
    unknown_gpu_sensors = set(gpu_sensors) - {'hotspot', 'memory', 'voltage'}
    if unknown_gpu_sensors:
        raise ValueError(f'global.gpu_sensors contains unsupported metric aliases: {sorted(unknown_gpu_sensors)}')
    for alias, sensor_id in gpu_sensors.items():
        if not isinstance(sensor_id, str) or not sensor_id.strip():
            raise ValueError(f'global.gpu_sensors.{alias} must be a non-empty LACT sensor key')
    memory_sensors = g.get('memory_sensors', {})
    if not isinstance(memory_sensors, dict):
        raise ValueError('global.memory_sensors must be an object')
    unknown_memory_sensors = set(memory_sensors) - {'temperature'}
    if unknown_memory_sensors:
        raise ValueError(
            f'global.memory_sensors contains unsupported metric aliases: {sorted(unknown_memory_sensors)}'
        )
    for alias, sensor_id in memory_sensors.items():
        if not isinstance(sensor_id, str) or not sensor_id.strip():
            raise ValueError(f'global.memory_sensors.{alias} must be a non-empty sensor identifier')

    lact_socket = g.get('lact_socket', '/run/lactd.sock')
    if not isinstance(lact_socket, str) or not lact_socket.strip():
        raise ValueError('global.lact_socket must be a non-empty path')
    lact_timeout = g.get('lact_timeout_ms', 250)
    if type(lact_timeout) is not int or not 50 <= lact_timeout <= 5000:
        raise ValueError('global.lact_timeout_ms must be an integer from 50 to 5000')

    if 'interval_limits' not in g:
        raise ValueError('global.interval_limits is required in configuration version 4')
    interval_limits = g['interval_limits']
    if not isinstance(interval_limits, dict) or set(interval_limits) != {'static', 'dynamic'}:
        raise ValueError("global.interval_limits must define exactly 'static' and 'dynamic'")
    normalized_interval_limits = {}
    for interval_class in ('static', 'dynamic'):
        limits = interval_limits[interval_class]
        if not isinstance(limits, dict) or set(limits) != {'min_ms', 'max_ms'}:
            raise ValueError(
                f'global.interval_limits.{interval_class} must contain exactly min_ms and max_ms'
            )
        minimum = limits['min_ms']
        maximum = limits['max_ms']
        if type(minimum) is not int or minimum < 1:
            raise ValueError(
                f'global.interval_limits.{interval_class}.min_ms must be a positive integer'
            )
        if maximum is not None and (type(maximum) is not int or maximum < 1):
            raise ValueError(
                f'global.interval_limits.{interval_class}.max_ms must be a positive integer or null'
            )
        if maximum is not None and maximum < minimum:
            raise ValueError(
                f'global.interval_limits.{interval_class}.max_ms must be greater than or equal to min_ms'
            )
        normalized_interval_limits[interval_class] = {'min_ms': minimum, 'max_ms': maximum}

    for key, default, lo, hi in [
        ('scheduler_resolution_ms', 100, 25, 5000),
        ('config_reload_interval_ms', 5000, 500, 3600000),
        ('worker_count', 4, 1, 64),
        ('cpu_utilization_sample_ms', 500, 25, 1000),
        ('cpu_power_sample_ms', 500, 25, 1000),
    ]:
        value = g.get(key, default)
        if type(value) is not int or not lo <= value <= hi:
            raise ValueError(f'global.{key} must be an integer from {lo} to {hi}')
    if not (set(FUNCTIONS) == set(OUTPUTS) == set(INTERVAL_CLASSES)) or any(
        interval_class not in ('static', 'dynamic')
        for interval_class in INTERVAL_CLASSES.values()
    ):
        raise ValueError(
            'collector registry is inconsistent: FUNCTIONS, OUTPUTS, and '
            'INTERVAL_CLASSES must contain identical function names and valid classes'
        )
    used_functions = []
    for jid, job in jobs.items():
        if not isinstance(jid, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', jid):
            raise ValueError(f'invalid job ID: {jid!r}')
        if not isinstance(job, dict):
            raise ValueError(f'jobs.{jid} must be an object')
        function_name = job.get('function')
        if not isinstance(function_name, str) or not re.fullmatch(r'[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*', function_name):
            raise ValueError(f'jobs.{jid}.function must be a module.function name')
        if function_name not in FUNCTIONS or function_name not in OUTPUTS:
            raise ValueError(f'jobs.{jid}.function is not registered: {function_name!r}')
        used_functions.append(function_name)
        if not isinstance(job.get('enabled', True), bool):
            raise ValueError(f'jobs.{jid}.enabled must be boolean')
        interval_ms = job.get('interval_ms')
        if type(interval_ms) is not int or interval_ms < 1:
            raise ValueError(f'jobs.{jid}.interval_ms must be a positive integer')
        interval_class = INTERVAL_CLASSES[function_name]
        limits = normalized_interval_limits[interval_class]
        minimum, maximum = limits['min_ms'], limits['max_ms']
        if interval_ms < minimum or (maximum is not None and interval_ms > maximum):
            upper = 'unbounded' if maximum is None else str(maximum)
            raise ValueError(
                f'jobs.{jid}.interval_ms={interval_ms} is outside the configured '
                f'{interval_class} interval limits ({minimum}..{upper} ms)'
            )
        if type(job.get('timeout_ms')) is not int or not 50 <= job['timeout_ms'] <= 120000:
            raise ValueError(f'jobs.{jid}.timeout_ms must be 50..120000')
        outputs = OUTPUTS[function_name]
        if not isinstance(outputs, dict) or not outputs:
            raise ValueError(f'registered function {function_name!r} has no output definitions')
        for metric_id, unit in outputs.items():
            if not isinstance(metric_id, str) or not re.fullmatch(r'[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+', metric_id):
                raise ValueError(f'invalid metric ID {metric_id!r} registered for {function_name!r}')
            if not isinstance(unit, str) or not unit:
                raise ValueError(f'invalid unit for metric {metric_id!r}')
    if len(used_functions) != len(set(used_functions)):
        raise ValueError('each configured job must use a unique collector function')
    return c


def load_config(p):
    return validate_config(json.loads(p.read_text())), p.stat().st_mtime_ns


def _run_graphics_subprocess(settings, timeout_ms):
    """Run graphics discovery in a disposable process to release driver state."""
    payload = json.dumps(settings, ensure_ascii=False, allow_nan=False)
    root = Path(__file__).resolve().parent
    command = [sys.executable, '-m', 'helpers.graphics_worker']
    process = subprocess.Popen(
        command,
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )

    def terminate_process_group():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()

    try:
        stdout, stderr = process.communicate(
            input=payload,
            timeout=max(0.05, timeout_ms / 1000),
        )
    except subprocess.TimeoutExpired as exc:
        terminate_process_group()
        raise TimeoutError(f'graphics discovery subprocess timed out after {timeout_ms} ms') from exc
    except BaseException:
        terminate_process_group()
        raise

    if process.returncode != 0:
        detail = (stderr or stdout or f'exit status {process.returncode}').strip()
        raise RuntimeError(f'graphics discovery subprocess failed: {detail[-4000:]}')
    try:
        result = json.loads(stdout)
    except (TypeError, ValueError) as exc:
        raise RuntimeError('graphics discovery subprocess returned invalid JSON') from exc
    if not isinstance(result, dict):
        raise TypeError('graphics discovery subprocess must return a metric dictionary')
    return result


def run_collector(function_name, settings):
    """Invoke a collector; isolate graphics discovery from the resident daemon."""
    if function_name == 'graphics.collect_static':
        timeout_ms = settings.get('_remaining_timeout_ms', settings['timeout_ms'])
        child_settings = {key: value for key, value in settings.items() if key != '_remaining_timeout_ms'}
        result = _run_graphics_subprocess(child_settings, timeout_ms)
    else:
        result = FUNCTIONS[function_name](settings)
    if not isinstance(result, dict):
        raise TypeError('collector must return a metric dictionary')
    return result


def run_collector_timed(function_name, settings, submitted_mono):
    """Run a collector and measure queue wait separately from execution time."""
    worker_start_mono = time.monotonic()
    start_epoch = time.time()
    queue_wait_ms = max(0.0, (worker_start_mono - submitted_mono) * 1000)
    if function_name == 'graphics.collect_static':
        settings = dict(settings)
        settings['_remaining_timeout_ms'] = max(50, settings['timeout_ms'] - int(queue_wait_ms))
    result = run_collector(function_name, settings)
    end_epoch = time.time()
    execution_duration_ms = (time.monotonic() - worker_start_mono) * 1000
    return result, start_epoch, end_epoch, queue_wait_ms, execution_duration_ms


def atomic_write(p, data):
    fd, tmp = tempfile.mkstemp(prefix=p.name + '.', suffix='.tmp', dir=p.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            f.flush()
            os.fchmod(f.fileno(), 0o644)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_cache(p):
    try:
        d = json.loads(p.read_text())
        if d.get('schema_version') == CACHE_SCHEMA_VERSION and isinstance(d.get('metrics'), dict):
            return d
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {'schema_version': CACHE_SCHEMA_VERSION, 'collector': {}, 'metrics': {}}


def _dynamic_unit(fn, metric_id):
    for pattern, unit in DYNAMIC_OUTPUTS.get(fn, ()):
        if re.fullmatch(pattern, metric_id):
            return unit
    return None


def fail_job(cache, jid, fn, message, attempted):
    optional = OPTIONAL_OUTPUTS.get(fn, set())
    for mid, unit in OUTPUTS[fn].items():
        # Do not create cache entries for optional metrics that have never
        # been configured. Existing optional records are retained as stale.
        if mid in optional and mid not in cache['metrics']:
            continue
        old = cache['metrics'].get(mid, {})
        cache['metrics'][mid] = {
            **old,
            'value': old.get('value'),
            'unit': old.get('unit', unit),
            'source': jid,
            'stale': True,
            'error': message,
            'last_attempt_at': attempted,
        }

    # Runtime-discovered outputs (PSI and zram) are also retained as stale
    # after a failed collection, but are never synthesized before first seen.
    for mid, old in cache['metrics'].items():
        if old.get('source') == jid and _dynamic_unit(fn, mid) is not None:
            old.update({
                'stale': True,
                'error': message,
                'last_attempt_at': attempted,
            })


def commit_job(
    cache, jid, fn, result, start_epoch, end_epoch, interval,
    queue_wait_ms=0.0, execution_duration_ms=None
):
    expected = OUTPUTS[fn]
    optional = OPTIONAL_OUTPUTS.get(fn, set())
    required = set(expected) - optional
    allowed_dynamic = {
        mid: _dynamic_unit(fn, mid) for mid in result if mid not in expected
    }
    invalid_dynamic = {mid for mid, unit in allowed_dynamic.items() if unit is None}
    if not required.issubset(result) or invalid_dynamic:
        raise ValueError(
            f'returned metric IDs differ; required {sorted(required)}, '
            f'allowed fixed IDs {sorted(expected)} and registered dynamic IDs, '
            f'unregistered metric IDs {sorted(invalid_dynamic)}'
        )

    # Validate the complete result before mutating the cache.
    prepared = {}
    units = {}
    for mid, item in result.items():
        unit = expected[mid] if mid in expected else allowed_dynamic[mid]
        units[mid] = unit
        if not isinstance(item, dict) or 'value' not in item:
            raise ValueError(f'{mid} must contain value and unit')
        if item.get('unit', unit) != unit:
            raise ValueError(f'{mid} has incorrect unit')
        value = item['value']
        if isinstance(value, float) and (value != value or value in (float('inf'), float('-inf'))):
            raise ValueError(f'{mid} is non-finite')
        prepared[mid] = value

    duration = round(
        execution_duration_ms if execution_duration_ms is not None
        else (end_epoch - start_epoch) * 1000, 3
    )

    for mid in optional - set(result):
        cache['metrics'].pop(mid, None)

    # Runtime-discovered outputs that disappear (for example, a removed zram
    # device or unavailable PSI interface) are removed after a successful scan.
    for mid, old in list(cache['metrics'].items()):
        if old.get('source') == jid and _dynamic_unit(fn, mid) is not None and mid not in result:
            cache['metrics'].pop(mid, None)
    for mid, value in prepared.items():
        cache['metrics'][mid] = {
            'value': value,
            'unit': units[mid],
            'collected_at': stamp(end_epoch),
            'timestamp_epoch': end_epoch,
            'configured_interval_ms': interval,
            # Keep the legacy field, but define it as worker execution time.
            'collection_duration_ms': duration,
            'execution_duration_ms': duration,
            'queue_wait_ms': round(queue_wait_ms, 3),
            'source': jid,
            'stale': False,
            'error': None,
        }


def on_signal(*_):
    global STOP
    STOP = True


def publish_failure(cache, jid, state, message):
    attempted = stamp()
    fail_job(cache, jid, state['function'], message, attempted)
    print(f'{jid}: {message}', flush=True)


def ensure_runtime_directory(path):
    """Create/verify a root-owned runtime directory without following symlinks."""
    path = Path(path)
    try:
        path.mkdir(mode=0o755, parents=False, exist_ok=True)
    except FileExistsError:
        pass
    info = path.lstat()
    if not path.is_dir() or path.is_symlink() or info.st_uid != 0:
        raise PermissionError(f"unsafe runtime directory (must be a real root-owned directory): {path}")
    os.chmod(path, 0o755)


def main():
    ap = argparse.ArgumentParser(description='Job-centric system telemetry collector')
    ap.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    ap.add_argument('--check-config', action='store_true')
    ap.add_argument('--list-jobs', action='store_true', help='list configured jobs and registered collector functions')
    a = ap.parse_args()

    config, mtime = load_config(a.config)
    if a.list_jobs:
        print(f'Configuration: {a.config}')
        print(f'Configured jobs: {len(config["jobs"])} | Registered functions: {len(FUNCTIONS)}')
        print()
        print(f'{"JOB ID":<24} {"FUNCTION":<36} {"CLASS":<8} {"STATE":<9} {"INTERVAL":>10} {"TIMEOUT":>9}')
        print('-' * 105)
        configured_functions = set()
        for jid, job in config['jobs'].items():
            fn = job['function']
            configured_functions.add(fn)
            state = 'enabled' if job.get('enabled', True) else 'disabled'
            interval_class = INTERVAL_CLASSES[fn]
            print(
                f'{jid:<24} {fn:<36} {interval_class:<8} {state:<9} '
                f'{job["interval_ms"]:>7} ms {job["timeout_ms"]:>6} ms'
            )
        unconfigured = sorted(set(FUNCTIONS) - configured_functions)
        print()
        print('Registered functions not configured:')
        if unconfigured:
            for fn in unconfigured:
                print(f'  {fn}')
        else:
            print('  (none)')
        return 0
    if a.check_config:
        funcs = [j['function'] for j in config['jobs'].values()]
        print(
            f'Configuration OK: {a.config}\nJobs: {len(config["jobs"])}\n'
            f'Unique functions: {len(set(funcs))}\nRegistered functions: {len(FUNCTIONS)}'
        )
        if len(funcs) != len(set(funcs)):
            raise SystemExit('job/function cardinality invariant failed')
        if any(fn not in FUNCTIONS for fn in funcs):
            raise SystemExit('configuration references an unregistered function')
        return 0

    g = config['global']
    cache_path = path_expand(g.get('cache_path', '/run/system-telemetry/metrics.json'))
    lock_path = path_expand(g.get('lock_path', '/run/system-telemetry/collector.lock'))
    ensure_runtime_directory(cache_path.parent)
    if lock_path.parent != cache_path.parent:
        ensure_runtime_directory(lock_path.parent)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    lock_info = os.fstat(lock_fd)
    if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != 0:
        os.close(lock_fd)
        raise PermissionError(f'unsafe lock file: {lock_path}')
    os.fchmod(lock_fd, 0o600)
    with os.fdopen(lock_fd, 'r+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('another telemetry collector holds the lock')
        cache = read_cache(cache_path)
        network_previous = {'value': {}, 'timestamp_epoch': None}
        cache['collector'] = {
            'name': 'system-telemetry',
            'version': VERSION,
            'pid': os.getpid(),
            'hostname': os.uname().nodename,
            'started_at': stamp(),
            'config_path': str(a.config),
        }
        atomic_write(cache_path, cache)

        workers = g.get('worker_count', 4)
        resolution = g.get('scheduler_resolution_ms', 100) / 1000
        reload_s = g.get('config_reload_interval_ms', 5000) / 1000
        due = {jid: 0.0 for jid in config['jobs']}
        active: dict[str, dict] = {}
        last_reload = time.monotonic()

        print(f'Started {len(config["jobs"])} jobs; {workers} thread workers', flush=True)
        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='telemetry')
        try:
            while not STOP:
                now = time.monotonic()

                if now - last_reload >= reload_s:
                    last_reload = now
                    try:
                        fresh, new_mtime = load_config(a.config)
                        if new_mtime != mtime:
                            for key in ('worker_count', 'cache_path', 'lock_path'):
                                if fresh['global'].get(key) != config['global'].get(key):
                                    raise ValueError(f'global.{key} requires service restart')
                            config, mtime = fresh, new_mtime
                            resolution = config['global'].get('scheduler_resolution_ms', 100) / 1000
                            for jid in config['jobs']:
                                due[jid] = now
                            for jid in active:
                                due.setdefault(jid, now)
                            for jid in list(due):
                                if jid not in config['jobs'] and jid not in active:
                                    due.pop(jid, None)
                            print('Configuration reloaded; jobs rescheduled', flush=True)
                    except Exception as e:
                        print(f'Configuration reload failed: {e}', flush=True)

                # Harvest completed futures and publish timeout failures. Changes are
                # committed once at the end of this scheduler tick.
                dirty = False
                for jid, state in list(active.items()):
                    future: Future = state['future']

                    if state['timed_out']:
                        # A running Python thread cannot be forcibly stopped. Keep
                        # its slot reserved until it returns, and discard its result.
                        if future.done():
                            active.pop(jid, None)
                            if jid in config['jobs']:
                                due[jid] = time.monotonic() + interval_delay_seconds(state['interval_ms'])
                            else:
                                due.pop(jid, None)
                        continue

                    if future.done():
                        end_epoch = time.time()
                        attempted = stamp(end_epoch)
                        try:
                            (
                                result, start_epoch, end_epoch,
                                queue_wait_ms, execution_duration_ms
                            ) = future.result()
                            commit_job(
                                cache, jid, state['function'], result,
                                start_epoch, end_epoch, state['interval_ms'],
                                queue_wait_ms, execution_duration_ms
                            )
                            if state['function'] == 'network.collect_counters':
                                item = result.get('network.interface_counters', {})
                                if isinstance(item, dict) and isinstance(item.get('value'), dict):
                                    network_previous = {'value': item['value'], 'timestamp_epoch': end_epoch}
                        except BaseException as e:
                            message = f'{type(e).__name__}: {e}'
                            fail_job(cache, jid, state['function'], message, attempted)
                            print(f'{jid} failed: {message}', flush=True)
                        dirty = True
                        active.pop(jid, None)
                        if jid in config['jobs']:
                            due[jid] = time.monotonic() + interval_delay_seconds(state['interval_ms'])
                        else:
                            due.pop(jid, None)
                        continue

                    if now >= state['deadline']:
                        message = f'timed out after {state["timeout_ms"]} ms'
                        state['timed_out'] = True
                        publish_failure(cache, jid, state, message)
                        dirty = True
                        # This only succeeds if the task has not started. A running
                        # task remains tracked until it exits; its late result is ignored.
                        if future.cancel():
                            active.pop(jid, None)
                            if jid in config['jobs']:
                                due[jid] = time.monotonic() + interval_delay_seconds(state['interval_ms'])
                            else:
                                due.pop(jid, None)

                slots = workers - len(active)
                if slots > 0:
                    for jid, jcfg in config['jobs'].items():
                        if slots <= 0:
                            break
                        if not jcfg.get('enabled', True) or jid in active or now < due.get(jid, 0.0):
                            continue

                        function_name = jcfg['function']
                        settings = dict(config['global'])
                        settings['timeout_ms'] = jcfg['timeout_ms']
                        if function_name == 'network.collect_counters':
                            settings['_previous_counters'] = network_previous['value']
                            settings['_previous_timestamp_epoch'] = network_previous['timestamp_epoch']
                        submitted_mono = time.monotonic()
                        future = executor.submit(
                            run_collector_timed, function_name, settings, submitted_mono
                        )
                        active[jid] = {
                            'future': future,
                            'function': function_name,
                            'submitted_mono': submitted_mono,
                            'deadline': submitted_mono + jcfg['timeout_ms'] / 1000,
                            'timeout_ms': jcfg['timeout_ms'],
                            'interval_ms': jcfg['interval_ms'],
                            'timed_out': False,
                        }
                        slots -= 1

                if dirty:
                    cache['collector']['updated_at'] = stamp()
                    atomic_write(cache_path, cache)

                time.sleep(resolution)
        finally:
            # Cancel tasks that have not started and wait for bounded in-flight
            # collectors to return before the service process exits.
            executor.shutdown(wait=True, cancel_futures=True)

        print('Telemetry collector stopped', flush=True)

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
