r"""
Process status, MC_Editor launcher, plugin install verifier, and multi-source streaming log reader.

Fixes applied:
- check_plugin_installation verifies the official ExtPlugin path:
  MCX64Editor\ExtPlugins\MC_MCP_Bridge\ and auto-load entry in %LOCALAPPDATA%\Netease\MCEditor\app.json
- get_process_status forces UTF-8 console output inside PowerShell so Chinese paths never trigger
  UnicodeDecodeError under PYTHONUTF8=1
- read_logs streams tail chunks from large log files with UTF-8 -> GB18030 decoding so Chinese Windows
  engine/ModPC logs never turn into mojibake
"""

from __future__ import annotations

import json
import os
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

from .workspace import get_default_editor_dir, get_default_work_root


REQUIRED_PLUGIN_FILES = [
    "MC_MCP_Bridge/__init__.py",
    "MC_MCP_Bridge/PluginProperty.py",
    "MC_MCP_Bridge/Plugin.py",
    "MC_MCP_Bridge/server.py",
    "MC_MCP_Bridge/handlers.py",
    "MC_MCP_Bridge/model_auditor.py",
    "MC_MCP_Bridge/registry.py",
    "MC_MCP_Bridge/dispatcher.py",
    "MC_MCP_Bridge/bridge_state.py",
]


def get_process_status() -> dict[str, Any]:
    """Inspect running NetEase MCStudio / MC_Editor / Minecraft test client processes."""
    targets = {
        "MCStudio.exe",
        "MC_Editor.exe",
        "Minecraft.Windows.Editor.exe",
        "Minecraft.Windows.exe",
    }
    found: list[dict[str, Any]] = []
    if os.name == "nt":
        ps_cmd = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -in @('MCStudio.exe','MC_Editor.exe','Minecraft.Windows.Editor.exe','Minecraft.Windows.exe') } | "
            "Select-Object ProcessId, Name, ExecutablePath, CommandLine | ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            out = (proc.stdout or "").strip()
            if out:
                parsed = json.loads(out)
                if isinstance(parsed, dict):
                    parsed = [parsed]
                for item in parsed:
                    found.append(
                        {
                            "pid": item.get("ProcessId"),
                            "name": item.get("Name"),
                            "path": item.get("ExecutablePath"),
                            "command_line": (item.get("CommandLine") or "")[:400],
                        }
                    )
        except Exception as exc:
            return {"ok": False, "error": str(exc), "processes": []}

    running_names = {p["name"] for p in found}
    return {
        "ok": True,
        "mcstudio_running": "MCStudio.exe" in running_names,
        "editor_running": "MC_Editor.exe" in running_names,
        "editor_engine_running": "Minecraft.Windows.Editor.exe" in running_names,
        "modpc_game_running": "Minecraft.Windows.exe" in running_names,
        "processes": found,
        "checked_targets": sorted(targets),
    }


def _decode_log_line(raw_line: bytes) -> str:
    """Decode a log line cleanly: try strict UTF-8 first, then GB18030 (CP936/GBK) for Chinese Windows logs."""
    try:
        return raw_line.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        return raw_line.decode("gb18030", errors="replace").rstrip("\r\n")


def _find_latest_log(source: str) -> Path | None:
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    localappdata = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))

    if source == "edit_log":
        p = get_default_work_root() / "editor" / "edit.log"
        return p if p.is_file() else None

    if source == "mcstudio":
        base = localappdata / "Netease" / "MCStudio" / "log"
        if not base.is_dir():
            return None
        candidates = [
            p for p in base.rglob("*.log")
            if p.is_file() and "errorlogs" not in [part.lower() for part in p.parts]
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0]

    patterns: dict[str, tuple[Path, str]] = {
        "sunshine": (appdata / "Sunshine" / "Log", "Sunshine.*.log"),
        "sunshine_game": (appdata / "Sunshine" / "Log", "SunshineGame.*.log"),
        "editor_engine": (get_default_editor_dir() / "Game" / "logs", "Engine.*.log"),
        "modpc_error": (localappdata / "Netease" / "MCStudio" / "log" / "x64_mc" / "errorlogs", "*.log"),
    }
    if source not in patterns:
        allowed = sorted(list(patterns.keys()) + ["mcstudio", "edit_log"])
        raise ValueError(f"Unknown log source '{source}'. Choose one of: {', '.join(allowed)}")

    base, glob_pat = patterns[source]
    if not base.is_dir():
        return None
    candidates = [p for p in base.glob(glob_pat) if p.is_file()]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _read_tail_streaming(
    log_path: Path,
    tail: int,
    filter_text: str | None = None,
    level: str | None = None,
    max_scan_bytes: int = 8 * 1024 * 1024,
) -> tuple[list[str], int, bool]:
    """Stream lines from the tail window (up to max_scan_bytes) to avoid OOM on giant engine logs."""
    file_size = log_path.stat().st_size
    truncated_head = file_size > max_scan_bytes
    lvl_up = level.upper() if level else None
    ft_low = filter_text.lower() if filter_text else None

    ring: deque[str] = deque(maxlen=tail)
    matched = 0
    with log_path.open("rb") as f:
        if truncated_head:
            f.seek(file_size - max_scan_bytes)
            f.readline()  # discard partial first line
        for raw_line in f:
            line = _decode_log_line(raw_line)
            if lvl_up and lvl_up not in line.upper():
                continue
            if ft_low and ft_low not in line.lower():
                continue
            matched += 1
            ring.append(line)
    return list(ring), matched, truncated_head


def read_logs(
    source: str = "sunshine",
    tail: int = 120,
    filter_text: str | None = None,
    level: str | None = None,
) -> dict[str, Any]:
    """Read tail lines from the latest NetEase Editor / MCStudio / ModPC log file."""
    log_path = _find_latest_log(source)
    if log_path is None:
        return {
            "ok": False,
            "source": source,
            "error": f"No log files found for source '{source}'",
            "lines": [],
        }

    tail = max(1, min(int(tail), 1000))
    selected, matched, truncated_head = _read_tail_streaming(
        log_path, tail=tail, filter_text=filter_text, level=level
    )
    return {
        "ok": True,
        "source": source,
        "file": str(log_path),
        "file_size_bytes": log_path.stat().st_size,
        "mtime": log_path.stat().st_mtime,
        "scanned_tail_window_only": truncated_head,
        "matched_lines": matched,
        "returned_lines": len(selected),
        "content": "\n".join(selected),
    }


def check_plugin_installation(editor_dir: Path | None = None) -> dict[str, Any]:
    """
    Verify MC_MCP_Bridge is installed as an official NetEase ExtPlugin at
    MCX64Editor\\ExtPlugins\\MC_MCP_Bridge\\ and registered for auto-load in
    %LOCALAPPDATA%\\Netease\\MCEditor\\app.json (MCController.loadLastPlugins()).
    """
    ed = Path(editor_dir) if editor_dir else get_default_editor_dir()
    plugin_dir = ed / "ExtPlugins" / "MC_MCP_Bridge"
    stale_core_dir = ed / "Plugins" / "MC_MCP_Bridge"
    localappdata = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    app_json_path = localappdata / "Netease" / "MCEditor" / "app.json"

    req_names = [Path(f).name for f in REQUIRED_PLUGIN_FILES]
    missing = [name for name in req_names if not (plugin_dir / name).is_file()]

    auto_load_enabled = False
    if app_json_path.is_file():
        try:
            app_data = json.loads(app_json_path.read_text(encoding="utf-8-sig"))
            ext_list = app_data.get("ExtPlugins", []) if isinstance(app_data, dict) else []
            auto_load_enabled = isinstance(ext_list, list) and "MC_MCP_Bridge" in ext_list
        except Exception:
            auto_load_enabled = False

    return {
        "editor_dir": str(ed),
        "editor_exe_exists": (ed / "MC_Editor.exe").is_file(),
        "plugin_dir": str(plugin_dir),
        "installed": len(missing) == 0,
        "missing_files": missing,
        "auto_load_enabled": auto_load_enabled,
        "app_json": str(app_json_path),
        "stale_plugins_dir_present": stale_core_dir.exists(),
    }


def launch_editor_for_project(project_dir: Path, editor_dir: Path | None = None) -> dict[str, Any]:
    """
    Launch MC_Editor.exe pointing at a project's studio.json (if present).
    Note: Opening directly from MCStudio UI is still recommended when StudioPort sync is needed.
    """
    ed = Path(editor_dir) if editor_dir else get_default_editor_dir()
    exe = ed / "MC_Editor.exe"
    if not exe.is_file():
        raise FileNotFoundError(f"MC_Editor.exe not found at {exe}")

    studio_json = project_dir / "studio.json"
    cmd = [str(exe)]
    if studio_json.is_file():
        cmd.append(str(studio_json))

    proc = subprocess.Popen(
        cmd,
        cwd=str(ed),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    return {
        "ok": True,
        "pid": proc.pid,
        "command": cmd,
        "note": "MC_Editor.exe started. Wait ~8-15 seconds for Sunshine plugins & MC_MCP_Bridge to register, then call editor_status.",
    }
