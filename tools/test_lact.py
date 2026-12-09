#!/usr/bin/env python3
"""Inspect LACT's read-only dynamic temperature API without device_info calls."""
from __future__ import annotations

import argparse
import json
import socket
import sys


def request(sock, command, args=None):
    payload = {"command": command}
    if args is not None:
        payload["args"] = args
    sock.sendall(json.dumps(payload, separators=(",", ":")).encode() + b"\n")
    stream = sock.makefile("rb")
    try:
        line = stream.readline()
    finally:
        stream.close()
    if not line:
        raise RuntimeError(f"LACT closed the socket during {command}")
    response = json.loads(line)
    if response.get("status") != "ok":
        raise RuntimeError(f"LACT {command} failed: {response.get('data')}")
    return response.get("data")


def normalize_bus_id(value):
    value = value.strip().lower()
    if ":" not in value:
        raise ValueError(f"invalid PCI bus ID: {value!r}")
    domain, rest = value.split(":", 1)
    return f"{domain[-4:]}:{rest}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", default="/run/lactd.sock")
    parser.add_argument("--pci-bus-id", required=True,
                        help="GPU PCI address, e.g. 0000:01:00.0 or 00000000:01:00.0")
    parser.add_argument("--timeout-ms", type=int, default=1000)
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args()

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(max(0.05, args.timeout_ms / 1000.0))
    try:
        sock.connect(args.socket)
        devices = request(sock, "list_devices")
        wanted = normalize_bus_id(args.pci_bus_id)
        matches = [item for item in devices if normalize_bus_id(item["id"].rsplit("-", 1)[-1]) == wanted]
        if len(matches) != 1:
            raise RuntimeError(f"expected one LACT device for {wanted}, found {len(matches)}")
        device = matches[0]
        stats = request(sock, "device_stats", {"id": device["id"]})
        report = {
            "socket": args.socket,
            "device": device,
            "device_stats_temperatures": stats.get("temps"),
            "device_stats_temperature_keys": list((stats.get("temps") or {}).keys()),
            "device_stats_raw": stats,
            "commands_used": ["list_devices", "device_stats"],
            "device_info_called": False,
        }
        print(json.dumps(report, indent=2 if args.pretty else None, sort_keys=True))
    finally:
        sock.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"LACT diagnostic failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
