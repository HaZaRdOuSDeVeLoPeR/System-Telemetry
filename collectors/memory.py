import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
	sys.path.insert(0, ROOT)

from helpers.common import metric

def _read():
    d={}
    for line in Path('/proc/meminfo').read_text().splitlines():
        k,v=line.split(':',1); d[k]=int(v.strip().split()[0])
    return d

def _mib(v): return round(v/1024,1)

def collect_dynamic(s):
    d=_read(); total=d['MemTotal']; avail=d['MemAvailable']; st=d.get('SwapTotal',0); sf=d.get('SwapFree',0)
    return {'memory.ram_used_mib':metric(_mib(total-avail),'MiB'),'memory.ram_available_mib':metric(_mib(avail),'MiB'),'memory.swap_used_mib':metric(_mib(st-sf),'MiB')}

def collect_static(s):
    d=_read(); return {'memory.ram_total_mib':metric(_mib(d['MemTotal']),'MiB'),'memory.swap_total_mib':metric(_mib(d.get('SwapTotal',0)),'MiB')}
