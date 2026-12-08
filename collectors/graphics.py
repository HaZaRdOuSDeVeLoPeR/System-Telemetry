"""GPU identity, graphics API, and video acceleration capability collectors."""
from __future__ import annotations
import csv
import json
import re
import subprocess
from io import StringIO
from pathlib import Path
from .common import metric, run_command


def _optional_command(args, timeout_ms):
    try:
        return run_command(args, timeout_ms), None
    except (OSError, RuntimeError, TimeoutError) as exc:
        return None, f'{args[0]}: {exc}'


def _nvidia_query(fields, timeout_ms):
    raw = run_command(['nvidia-smi', f'--query-gpu={fields}', '--format=csv,noheader'], timeout_ms)
    rows = list(csv.reader(StringIO(raw), skipinitialspace=True))
    if not rows or len(rows[0]) != len(fields.split(',')):
        raise RuntimeError(f'unexpected nvidia-smi output: {raw!r}')
    return [v.strip() if v.strip().upper() not in {'N/A', '[N/A]', '[NOT SUPPORTED]', ''} else None for v in rows[0]]


def _normalize_pci_address(bus_id):
    """Normalize nvidia-smi's 8-digit PCI domain to sysfs BDF form."""
    if not bus_id:
        return None
    match = re.fullmatch(
        r'(?P<domain>[0-9a-fA-F]{4,8}):(?P<bus>[0-9a-fA-F]{2}):'
        r'(?P<device>[0-9a-fA-F]{2})\.(?P<function>[0-7])',
        bus_id.strip(),
    )
    if not match:
        return bus_id.strip().lower()
    domain = f"{int(match.group('domain'), 16):04x}"
    return f"{domain}:{match.group('bus').lower()}:{match.group('device').lower()}.{match.group('function')}"


def _numeric_value(value):
    """Parse numeric nvidia-smi values, tolerating display units and width suffixes."""
    if value is None:
        return None
    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*(?:MiB|MB|MHz|W|x)?\s*', str(value), re.IGNORECASE)
    return int(float(match.group(1))) if match else None


def _pci_details(bus_id):
    if not bus_id:
        return {}
    normalized = _normalize_pci_address(bus_id)
    dev = Path('/sys/bus/pci/devices') / normalized
    result = {'pci_address': normalized}
    for key, filename in [('vendor_id', 'vendor'), ('device_id', 'device'), ('subsystem_vendor_id', 'subsystem_vendor'), ('subsystem_device_id', 'subsystem_device'), ('pci_class', 'class')]:
        try:
            result[key] = (dev / filename).read_text().strip()
        except OSError:
            result[key] = None
    try:
        result['kernel_driver'] = (dev / 'driver').resolve().name
    except OSError:
        result['kernel_driver'] = None
    try:
        result['numa_node'] = int((dev / 'numa_node').read_text().strip())
    except (OSError, ValueError):
        result['numa_node'] = None
    return result


def collect_identity(s):
    fields = 'name,uuid,pci.bus_id,driver_version,vbios_version,memory.total'
    try:
        name, uuid, bus, driver, vbios, vram = _nvidia_query(fields, s['timeout_ms'])
        try:
            max_gen, max_width, cur_gen, cur_width = _nvidia_query('pcie.link.gen.max,pcie.link.width.max,pcie.link.gen.current,pcie.link.width.current', s['timeout_ms'])
        except (OSError, RuntimeError, TimeoutError):
            max_gen = max_width = cur_gen = cur_width = None
        info = _pci_details(bus)
        values = {
            'graphics.gpu.available': metric(True, 'bool'),
            'graphics.gpu.name': metric(name, 'text'),
            'graphics.gpu.uuid': metric(uuid, 'text'),
            'graphics.gpu.pci': metric(info, 'json'),
            'graphics.gpu.driver_version': metric(driver, 'text'),
            'graphics.gpu.vbios_version': metric(vbios, 'text'),
            'graphics.gpu.vram_total_mib': metric(_numeric_value(vram), 'MiB'),
            'graphics.gpu.pcie_link': metric({'current_generation': _numeric_value(cur_gen), 'current_width': _numeric_value(cur_width), 'maximum_generation': _numeric_value(max_gen), 'maximum_width': _numeric_value(max_width)}, 'json'),
        }
    except (OSError, RuntimeError, TimeoutError) as exc:
        values = {
            'graphics.gpu.available': metric(False, 'bool'), 'graphics.gpu.name': metric(None, 'text'), 'graphics.gpu.uuid': metric(None, 'text'),
            'graphics.gpu.pci': metric({'error': str(exc)}, 'json'), 'graphics.gpu.driver_version': metric(None, 'text'),
            'graphics.gpu.vbios_version': metric(None, 'text'), 'graphics.gpu.vram_total_mib': metric(None, 'MiB'),
            'graphics.gpu.pcie_link': metric({}, 'json'),
        }
        # Preserve a readable per-metric failure without failing unrelated jobs.
        values['graphics.gpu.name']['error'] = str(exc)
    return values


def _parse_glxinfo(text):
    result = {}
    for line in text.splitlines():
        m = re.match(r'\s*(OpenGL vendor string|OpenGL renderer string|OpenGL version string|OpenGL core profile version string|OpenGL shading language version string):\s*(.*)', line)
        if m:
            result[m.group(1).replace(' string', '').lower().replace(' ', '_')] = m.group(2).strip()
    return result


def _parse_vulkan(text):
    # Keep a compact, useful summary rather than the enormous full vulkaninfo dump.
    result = {'instance_version': None, 'devices': []}
    m = re.search(r'Vulkan Instance Version:\s*(\S+)', text)
    if m:
        result['instance_version'] = m.group(1)
    blocks = re.split(r'GPU\d+:', text)
    for block in blocks[1:]:
        device = {}
        for key, pattern in {
            'name': r'deviceName\s*=\s*(.+)', 'type': r'deviceType\s*=\s*(.+)',
            'api_version': r'apiVersion\s*=\s*(.+)', 'driver_version': r'driverVersion\s*=\s*(.+)',
            'vendor_id': r'vendorID\s*=\s*(.+)', 'device_id': r'deviceID\s*=\s*(.+)',
        }.items():
            m = re.search(pattern, block)
            if m: device[key] = m.group(1).strip()
        if device: result['devices'].append(device)
    return result


def collect_apis(s):
    timeout = max(250, s['timeout_ms'] // 3)
    cl, cl_err = _optional_command(['clinfo'], timeout)
    if cl is None:
        opencl = {'available': False, 'platforms': [], 'error': cl_err}
    else:
        opencl = {'available': True, 'summary': cl[:24000]}
    gl, gl_err = _optional_command(['glxinfo', '-B'], timeout)
    if gl is None:
        opengl = {'available': False, 'details': {}, 'error': gl_err}
    else:
        opengl = {'available': True, 'details': _parse_glxinfo(gl)}
    vk, vk_err = _optional_command(['vulkaninfo', '--summary'], timeout)
    if vk is None:
        vulkan = {'available': False, 'details': {}, 'error': vk_err}
    else:
        vulkan = {'available': True, 'details': _parse_vulkan(vk)}
    return {'graphics.opencl': metric(opencl, 'json'), 'graphics.opengl': metric(opengl, 'json'), 'graphics.vulkan': metric(vulkan, 'json')}


def _parse_ffmpeg_list(text):
    """Return codec names from FFmpeg's six-column encoder/decoder listing."""
    codecs = []
    flag_pattern = re.compile(r'\s*[VAS\.][F\.][S\.][X\.][B\.][D\.]\s+(\S+)\s+')
    for line in text.splitlines():
        match = flag_pattern.match(line)
        if match and match.group(1) != '=':
            codecs.append(match.group(1))
    return codecs


def collect_video(s):
    timeout = max(250, s['timeout_ms'] // 3)
    try:
        proc = subprocess.run(['vainfo', '--display', 'drm', '--device', s.get('vaapi_device', '/dev/dri/renderD128')], capture_output=True, text=True, timeout=max(timeout, 50) / 1000, check=False)
        if proc.returncode == 0:
            va = (proc.stdout + '\n' + proc.stderr).strip()
            va_err = None
        else:
            va = None
            va_err = f'vainfo exited with status {proc.returncode}: {proc.stderr.strip()}'
    except (OSError, subprocess.TimeoutExpired) as exc:
        va, va_err = None, f'vainfo: {exc}'
    if va is None:
        va_info = {'available': False, 'driver': None, 'profiles': [], 'error': va_err}
    else:
        driver_match = re.search(r'Driver version:\s*(.+)', va)
        profiles = []
        for line in va.splitlines():
            m = re.search(r'VAProfile([A-Za-z0-9_]+)\s*:\s*VAEntrypoint([A-Za-z0-9_]+)', line)
            if m:
                profiles.append({'profile': m.group(1), 'entrypoint': m.group(2)})
        va_info = {'available': True, 'driver': driver_match.group(1).strip() if driver_match else None, 'profiles': profiles}
    ff, ff_err = _optional_command(['ffmpeg', '-hide_banner', '-encoders'], timeout)
    if ff is None:
        ffmpeg = {'available': False, 'encoders': [], 'error': ff_err}
    else:
        ffmpeg = {'available': True, 'encoders': _parse_ffmpeg_list(ff)}
    dec, dec_err = _optional_command(['ffmpeg', '-hide_banner', '-decoders'], timeout)
    if dec is None:
        ffmpeg['decoders_available'] = False
        ffmpeg['decoders_error'] = dec_err
        ffmpeg['decoders'] = []
    else:
        ffmpeg['decoders_available'] = True
        ffmpeg['decoders'] = _parse_ffmpeg_list(dec)
    return {'graphics.video.vaapi': metric(va_info, 'json'), 'graphics.video.ffmpeg': metric(ffmpeg, 'json')}
