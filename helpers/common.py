import subprocess

def run_command(args, timeout_ms):
    try:
        p=subprocess.run(args,capture_output=True,text=True,timeout=max(timeout_ms,50)/1000,check=False)
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(f'{args[0]} timed out after {timeout_ms} ms') from e
    if p.returncode and not p.stdout.strip():
        raise RuntimeError(f'{args[0]} failed: {p.stderr.strip() or p.returncode}')
    return p.stdout.strip()

def metric(value, unit):
    return {'value':value,'unit':unit}
