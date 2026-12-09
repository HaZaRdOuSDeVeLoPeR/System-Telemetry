"""Linux network interface, traffic, addressing, Wi-Fi, and public-IP telemetry."""
from __future__ import annotations
import sys
import json
import re
import time
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
	sys.path.insert(0, ROOT)

from helpers.common import metric, run_command

SYS_NET = Path('/sys/class/net')


def _read(path, default=None):
    try: return path.read_text().strip()
    except OSError: return default


def _read_int(path, default=None):
    try:
        value = int(path.read_text().strip())
        return value if value >= 0 else default
    except (OSError, ValueError):
        return default


def _run(args, timeout_ms):
    try: return run_command(args, timeout_ms)
    except (OSError, RuntimeError, TimeoutError): return None


def _pci_names(timeout_ms):
    raw = _run(['lspci', '-Dnn'], timeout_ms)
    names = {}
    if raw:
        for line in raw.splitlines():
            m = re.match(r'^(\S+)\s+.*?:\s*(.+)$', line)
            if m: names[m.group(1).lower()] = m.group(2).strip()
    return names


def _interfaces(s):
    out = []
    pci_names = _pci_names(s['timeout_ms'])
    for p in sorted(SYS_NET.iterdir()) if SYS_NET.exists() else []:
        ifname = p.name
        typ = 'loopback' if ifname == 'lo' else ('wireless' if (p / 'wireless').exists() else ('ethernet' if (p / 'device').exists() else 'virtual'))
        device = (p / 'device')
        item = {
            'name': ifname, 'type': typ,
            'ifindex': _read_int(p / 'ifindex'), 'operstate': _read(p / 'operstate'),
            'mac_address': _read(p / 'address') if s.get('network_include_mac', False) else None,
            'mtu': _read_int(p / 'mtu'), 'speed_mbps': _read_int(p / 'speed'),
            'duplex': _read(p / 'duplex'), 'carrier': _read_int(p / 'carrier'),
            'driver': None, 'pci_address': None, 'pci_name': None, 'vendor_id': None, 'device_id': None,
        }
        try:
            item['driver'] = (device / 'driver').resolve().name
            item['pci_address'] = (device / 'uevent').read_text().split('PCI_SLOT_NAME=')[1].splitlines()[0]
            item['pci_name'] = pci_names.get(item['pci_address'].lower())
        except (OSError, IndexError):
            pass
        for field, filename in [('vendor_id', 'vendor'), ('device_id', 'device')]:
            item[field] = _read(device / filename)
        out.append(item)
    return out


def collect_inventory(s):
    return {'network.interfaces': metric(_interfaces(s), 'json')}


def _read_counters():
    result = {}
    base = Path('/sys/class/net')
    for p in sorted(base.iterdir()) if base.exists() else []:
        stats = p / 'statistics'
        row = {}
        for name in ('rx_bytes', 'rx_packets', 'rx_errors', 'rx_dropped', 'tx_bytes', 'tx_packets', 'tx_errors', 'tx_dropped'):
            try: row[name] = int((stats / name).read_text().strip())
            except (OSError, ValueError): row[name] = None
        result[p.name] = row
    return result


def collect_counters(s):
    now = time.time()
    current = _read_counters()
    previous = s.get('_previous_counters', {})
    previous_time = s.get('_previous_timestamp_epoch')
    elapsed = now - previous_time if isinstance(previous_time, (int, float)) else None
    result = {}
    for name, counters in current.items():
        old = previous.get(name, {}) if isinstance(previous, dict) else {}
        row = dict(counters)
        for direction in ('rx', 'tx'):
            key = f'{direction}_bytes'
            rate = None
            if elapsed and elapsed > 0 and isinstance(counters.get(key), int) and isinstance(old.get(key), int):
                delta = counters[key] - old[key]
                if delta >= 0: rate = round(delta / elapsed, 2)
            row[f'{direction}_bytes_per_sec'] = rate
        result[name] = row
    return {'network.interface_counters': metric(result, 'json')}


def collect_addressing(s):
    probe_timeout = max(250, s['timeout_ms'] // 3)
    ip = _run(['ip', '-j', 'address', 'show'], probe_timeout)
    routes4 = _run(['ip', '-j', 'route', 'show', 'default'], probe_timeout)
    routes6 = _run(['ip', '-j', '-6', 'route', 'show', 'default'], probe_timeout)
    try: addresses = json.loads(ip) if ip else []
    except ValueError: addresses = []
    try: default4 = json.loads(routes4) if routes4 else []
    except ValueError: default4 = []
    try: default6 = json.loads(routes6) if routes6 else []
    except ValueError: default6 = []
    dns = []
    try:
        for line in Path('/etc/resolv.conf').read_text().splitlines():
            m = re.match(r'\s*nameserver\s+(\S+)', line)
            if m: dns.append(m.group(1))
    except OSError: pass
    compact = []
    for iface in addresses:
        compact.append({'name': iface.get('ifname'), 'state': iface.get('operstate'), 'addresses': ([a for a in iface.get('addr_info', []) if a.get('family') in ('inet', 'inet6')] if s.get('network_include_ip_addresses', True) else [])})
    return {'network.addressing': metric({'interfaces': compact, 'default_ipv4_routes': default4, 'default_ipv6_routes': default6, 'dns_servers': dns}, 'json')}


def collect_wifi(s):
    probe_timeout = max(200, s['timeout_ms'] // 3)
    raw = _run(['iw', 'dev'], probe_timeout)
    devices = []
    if raw:
        current = None
        for line in raw.splitlines():
            m = re.match(r'\s*Interface\s+(\S+)', line)
            if m:
                current = {'interface': m.group(1)}; devices.append(current)
            m = re.match(r'\s*type\s+(\S+)', line)
            if m and current is not None: current['type'] = m.group(1)
    link_timeout = max(100, s['timeout_ms'] // max(2, len(devices) + 1))
    for dev in devices:
        link = _run(['iw', 'dev', dev['interface'], 'link'], link_timeout)
        if not link: dev['connected'] = False; continue
        dev['connected'] = 'Not connected.' not in link
        for key, pattern in {
            'ssid': r'\bSSID:\s*(.+)', 'bssid': r'\bConnected to\s+([0-9a-f:]+)',
            'frequency_mhz': r'\bfreq:\s*(\d+)', 'signal_dbm': r'\bsignal:\s*(-?\d+)',
            'tx_bitrate_mbps': r'\btx bitrate:\s*([\d.]+)',
        }.items():
            m = re.search(pattern, link, re.I)
            if m and (key not in {'ssid', 'bssid'} or s.get('network_include_wifi_identity', False)):
                value = m.group(1).strip()
                if key in {'frequency_mhz', 'signal_dbm'}: value = int(value)
                elif key == 'tx_bitrate_mbps': value = float(value)
                dev[key] = value
    return {'network.wifi': metric(devices, 'json')}


def collect_public_ip(s):
    timeout = s['timeout_ms']
    ipv4 = _run(['curl', '-4', '-fsS', '--max-time', str(max(1, min(3, timeout // 2000))), 'https://api.ipify.org'], timeout)
    ipv6 = _run(['curl', '-6', '-fsS', '--max-time', str(max(1, min(3, timeout // 2000))), 'https://api6.ipify.org'], timeout)
    valid = lambda x, version: x if x and re.fullmatch(r'[0-9a-fA-F:.]+', x) else None
    return {'network.public_ipv4': metric(valid(ipv4, 4), 'text'), 'network.public_ipv6': metric(valid(ipv6, 6), 'text')}
