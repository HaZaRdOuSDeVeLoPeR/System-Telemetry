"""Inventory locally installed development tools and runtime versions."""
from __future__ import annotations

import shutil
import subprocess
from typing import Any

from core.models import Metric
from core.registry import register

# Each entry is a fixed, non-shell command. Keep this catalogue conservative:
# version probes must not start daemons, alter configuration, or contact networks.
TOOLS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("clang", ("clang", "--version")),
    ("clang++", ("clang++", "--version")),
    ("gcc", ("gcc", "--version")),
    ("g++", ("g++", "--version")),
    ("rustc", ("rustc", "--version")),
    ("cargo", ("cargo", "--version")),
    ("go", ("go", "version")),
    ("zig", ("zig", "version")),
    ("swift", ("swift", "--version")),
    ("python", ("python", "--version")),
    ("python3", ("python3", "--version")),
    ("pip", ("pip", "--version")),
    ("pip3", ("pip3", "--version")),
    ("uv", ("uv", "--version")),
    ("poetry", ("poetry", "--version")),
    ("conda", ("conda", "--version")),
    ("java", ("java", "--version")),
    ("javac", ("javac", "--version")),
    ("maven", ("mvn", "--version")),
    ("gradle", ("gradle", "--version")),
    ("node", ("node", "--version")),
    ("npm", ("npm", "--version")),
    ("pnpm", ("pnpm", "--version")),
    ("yarn", ("yarn", "--version")),
    ("bun", ("bun", "--version")),
    ("deno", ("deno", "--version")),
    ("ruby", ("ruby", "--version")),
    ("perl", ("perl", "--version")),
    ("php", ("php", "--version")),
    ("composer", ("composer", "--version")),
    ("dotnet", ("dotnet", "--version")),
    ("R", ("R", "--version")),
    ("julia", ("julia", "--version")),
    ("cmake", ("cmake", "--version")),
    ("ninja", ("ninja", "--version")),
    ("meson", ("meson", "--version")),
    ("make", ("make", "--version")),
    ("git", ("git", "--version")),
    ("vscode", ("code", "--version")),
    ("vscodium", ("codium", "--version")),
    ("docker", ("docker", "--version")),
    ("podman", ("podman", "--version")),
    ("kubectl", ("kubectl", "version", "--client")),
    ("terraform", ("terraform", "--version")),
    ("ansible", ("ansible", "--version")),
)


def _first_line(output: str) -> str | None:
    for line in output.splitlines():
        value = line.strip()
        if value:
            return value[:512]
    return None


def _package_version(executable: str, timeout_ms: int) -> tuple[str | None, str | None]:
    """Resolve an installed application's package version without launching it."""
    timeout = max(100, timeout_ms) / 1000.0
    managers = (
        ("pacman", ("pacman", "-Qqo", executable), "pacman"),
        ("dpkg-query", ("dpkg-query", "-S", executable), "dpkg"),
        ("rpm", ("rpm", "-qf", "--qf", "%{VERSION}-%{RELEASE}", executable), "rpm"),
    )
    found_manager = False
    errors: list[str] = []

    for manager, owner_args, kind in managers:
        manager_path = shutil.which(manager)
        if manager_path is None:
            continue
        found_manager = True
        try:
            if kind == "pacman":
                owner_result = subprocess.run(
                    [manager_path, *owner_args[1:]],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
                package = _first_line(owner_result.stdout)
                if owner_result.returncode != 0 or package is None:
                    detail = _first_line(owner_result.stderr) or f"exit status {owner_result.returncode}"
                    errors.append(f"pacman package-owner query failed: {detail}")
                    continue
                version_args = [manager_path, "-Q", package]
            elif kind == "dpkg":
                owner_result = subprocess.run(
                    [manager_path, *owner_args[1:]],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
                owner_line = _first_line(owner_result.stdout)
                if owner_result.returncode != 0 or owner_line is None or ": " not in owner_line:
                    detail = _first_line(owner_result.stderr) or f"exit status {owner_result.returncode}"
                    errors.append(f"dpkg package-owner query failed: {detail}")
                    continue
                package = owner_line.split(": ", 1)[0]
                version_args = [manager_path, "-W", "-f=${Version}", package]
            else:
                version_args = [manager_path, *owner_args[1:]]

            version_result = subprocess.run(
                version_args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                timeout=timeout,
                check=False,
            )
            version = _first_line(version_result.stdout)
            if version_result.returncode == 0 and version is not None:
                if kind == "pacman":
                    fields = version.split(maxsplit=1)
                    if len(fields) == 2:
                        version = fields[1]
                return version, None

            detail = _first_line(version_result.stderr) or f"exit status {version_result.returncode}"
            errors.append(f"{manager} version query failed: {detail}")
        except subprocess.TimeoutExpired:
            return None, f"{manager} package query timed out after {timeout_ms} ms"
        except OSError as exc:
            errors.append(f"{manager} package query failed: {str(exc)[:256]}")

    if errors:
        return None, "; ".join(errors)[:512]
    if not found_manager:
        return None, "no supported package manager found (pacman, dpkg-query, rpm)"
    return None, "package version could not be resolved"


def _collect_tool(name: str, args: tuple[str, ...], timeout_ms: int) -> dict[str, Metric]:
    prefix = f"development.{name}"
    executable = shutil.which(args[0])
    if executable is None:
        return {
            f"{prefix}.available": Metric(False, "bool", "PATH"),
            f"{prefix}.version": Metric(None, "text", "version-command"),
            f"{prefix}.path": Metric(None, "text", "PATH"),
        }

    if name == "vscode":
        version, error = _package_version(executable, timeout_ms)
        result = {
            f"{prefix}.available": Metric(True, "bool", "PATH"),
            f"{prefix}.version": Metric(version, "text", "package-manager"),
            f"{prefix}.path": Metric(executable, "text", "PATH"),
        }
        if error is not None:
            result[f"{prefix}.error"] = Metric(error, "text", "package-manager")
        return result

    try:
        completed = subprocess.run(
            [executable, *args[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=max(100, timeout_ms) / 1000.0,
            check=False,
        )
        output = "\n".join(part for part in (completed.stdout, completed.stderr) if part)
        version = _first_line(output)
        available = completed.returncode == 0 and version is not None
        result = {
            f"{prefix}.available": Metric(True, "bool", "PATH"),
            f"{prefix}.version": Metric(version if available else None, "text", "version-command"),
            f"{prefix}.path": Metric(executable, "text", "PATH"),
        }
        if not available:
            detail = f"exit status {completed.returncode}" if completed.returncode else "no version output"
            result[f"{prefix}.error"] = Metric(detail, "text", "version-command")
        return result
    except subprocess.TimeoutExpired:
        return {
            f"{prefix}.available": Metric(True, "bool", "PATH"),
            f"{prefix}.version": Metric(None, "text", "version-command"),
            f"{prefix}.path": Metric(executable, "text", "PATH"),
            f"{prefix}.error": Metric(f"timed out after {timeout_ms} ms", "text", "version-command"),
        }
    except OSError as exc:
        return {
            f"{prefix}.available": Metric(True, "bool", "PATH"),
            f"{prefix}.version": Metric(None, "text", "version-command"),
            f"{prefix}.path": Metric(executable, "text", "PATH"),
            f"{prefix}.error": Metric(str(exc)[:512], "text", "version-command"),
        }


@register("development.collect_metric")
def collect_development_inventory(settings: dict[str, Any]) -> dict[str, Metric]:
    """Collect a fixed catalogue of local tool versions without invoking a shell."""
    timeout_ms = settings.get("command_timeout_ms", 2000)
    if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms < 100:
        timeout_ms = 2000

    result: dict[str, Metric] = {}
    for name, args in TOOLS:
        result.update(_collect_tool(name, args, timeout_ms))
    return result
