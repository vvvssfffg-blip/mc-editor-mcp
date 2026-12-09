r"""
ModPC Playtest Config (.cppconfig / work.mcscfg) & Structured Log Error Extractor.

Inspired by TartaricAcid/MCStudioHelper, EaseCation/mcpywrap, and CoplayDev/unity-mcp:
- Lists & inspects recent ModPC .cppconfig playtest sessions (cooperative components, world rules, room info)
- Safely updates work.mcscfg test rules & cooperative SelectComponents list
- Extracts structured Python Tracebacks, JSON/Molang/Particle errors, and deduplicated error counts
  from modpc_error, sunshine, sunshine_game, editor_engine, and edit_log!
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .logs_and_process import _decode_log_line, _find_latest_log
from .workspace import DEFAULT_WORK_ROOT, assert_not_protected_mc_junction

DEFAULT_GAME_CONFIG_ROOT = Path(
    os.environ.get("MCSTUDIO_GAME_CONFIG_ROOT", r"E:\MCStudioDownload\game\config")
)


def get_default_game_config_root() -> Path:
    env = os.environ.get("MCSTUDIO_GAME_CONFIG_ROOT")
    return Path(env) if env else DEFAULT_GAME_CONFIG_ROOT

ALLOWED_WORK_TEST_KEYS = {
    "TestAllowCheat": bool,
    "TestAlwaysDay": bool,
    "TestDaylightCycle": bool,
    "TestKeepInventory": bool,
    "TestMobSpawn": bool,
    "TestMobGriefing": bool,
    "TestEntitiesDropLoot": bool,
    "TestWeatherCycle": bool,
    "TestCommandBlocksEnabled": bool,
    "TestGenerateBuildings": bool,
    "TestBonusChest": bool,
    "TestExperimentalHoliday": bool,
    "TestExperimentalBiomes": bool,
    "TestExperimentalModding": bool,
    "TestIsHardcore": bool,
    "TestStartWithMap": bool,
    "TestRandomTickSpeed": int,
    "TestCppMapType": int,
    "TestDifficulty": int,
    "TestCppGameMode": int,
    "TestRenderEngine": int,
    "TestSeed": str,
}


def list_playtest_configs(config_root: Path | None = None, limit: int = 20) -> dict[str, Any]:
    """List recent NetEase ModPC .cppconfig playtest configurations (cooperative addons & world rules)."""
    root = Path(config_root) if config_root else get_default_game_config_root()
    if not root.is_dir():
        return {"ok": True, "config_root": str(root), "count": 0, "configs": []}

    files = [p for p in root.rglob("*.cppconfig") if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    configs: list[dict[str, Any]] = []
    for f in files[: max(1, min(limit, 100))]:
        try:
            data = json.loads(f.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        wi = data.get("world_info") or {}
        ri = data.get("room_info") or {}
        comp_dict = data.get("LocalComponentPathsDict") or {}
        components = [
            {
                "id": cid,
                "work_path": cinfo.get("work_path") if isinstance(cinfo, dict) else None,
            }
            for cid, cinfo in comp_dict.items()
        ]
        configs.append(
            {
                "file": str(f),
                "level_id": wi.get("level_id") or f.stem,
                "world_name": wi.get("name"),
                "game_version": data.get("version"),
                "main_component_id": data.get("MainComponentId"),
                "components": components,
                "game_type": wi.get("game_type"),
                "difficulty": wi.get("difficulty"),
                "cheat": wi.get("cheat"),
                "cheat_info": wi.get("cheat_info"),
                "multiplayer": bool(ri.get("muiltClient")),
                "last_play_time": data.get("last_play_time"),
                "mtime": f.stat().st_mtime,
            }
        )
    return {"ok": True, "config_root": str(root), "count": len(configs), "configs": configs}


def update_work_test_settings(
    project_dir: Path,
    settings: dict[str, Any] | None = None,
    add_coop_components: list[str] | None = None,
    remove_coop_components: list[str] | None = None,
) -> dict[str, Any]:
    """
    Inspect or safely update a project's work.mcscfg test settings and cooperative SelectComponents list.
    Only whitelisted Test* keys and SelectComponents are modified.
    """
    assert_not_protected_mc_junction(project_dir)
    cfg_path = project_dir / "work.mcscfg"
    if not cfg_path.is_file():
        raise FileNotFoundError(f"work.mcscfg not found in project: {project_dir}")

    data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected work.mcscfg format in {cfg_path}")

    changed: dict[str, Any] = {}
    if settings:
        for k, v in settings.items():
            if k not in ALLOWED_WORK_TEST_KEYS:
                raise ValueError(
                    f"Unsupported work.mcscfg test key '{k}'. Allowed: {', '.join(sorted(ALLOWED_WORK_TEST_KEYS))}"
                )
            expected_t = ALLOWED_WORK_TEST_KEYS[k]
            if expected_t is bool:
                if not isinstance(v, bool):
                    raise ValueError(f"Key '{k}' expects bool, got {type(v).__name__}")
            elif expected_t is int:
                if not isinstance(v, int) or isinstance(v, bool):
                    raise ValueError(f"Key '{k}' expects int, got {type(v).__name__}")
            elif expected_t is str:
                if not isinstance(v, str):
                    raise ValueError(f"Key '{k}' expects str, got {type(v).__name__}")
            data[k] = v
            changed[k] = v

    select_list = data.get("SelectComponents")
    if not isinstance(select_list, list):
        select_list = []

    if add_coop_components:
        for cid in add_coop_components:
            cid_s = str(cid).strip()
            if cid_s and cid_s not in select_list:
                select_list.append(cid_s)
        data["SelectComponents"] = select_list
        changed["SelectComponents"] = list(select_list)

    if remove_coop_components:
        remove_set = {str(c).strip() for c in remove_coop_components}
        select_list = [c for c in select_list if c not in remove_set]
        data["SelectComponents"] = select_list
        changed["SelectComponents"] = list(select_list)

    if changed:
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "file": str(cfg_path),
        "updated": bool(changed),
        "changed": changed,
        "current_test_settings": {k: data.get(k) for k in sorted(ALLOWED_WORK_TEST_KEYS) if k in data},
        "select_components": data.get("SelectComponents") or [],
    }


_TB_START_RE = re.compile(r"Traceback \(most recent call last\):")
_TB_FRAME_RE = re.compile(r'File "([^"]+)", line (\d+)(?:, in (.+))?')
_LEADING_LOG_PREFIX_RE = re.compile(
    r"^(?:\[?\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\]?[ \t](?:(?:\[[A-Za-z0-9_.-]+\]|[A-Za-z0-9_.-]+[ \t]+(?:ERROR|WARN(?:ING)?|INFO|DEBUG|CRITICAL))(?:[ \t]*[:|-])?[ \t])?)"
)
_EXC_LINE_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Interrupt|Exit|Iteration|Fault|Failure))(?::\s*(.*)|\s*)$"
)
_GENERIC_COLON_EXC_RE = re.compile(r"^([A-Z][A-Za-z0-9_.]*):\s+(.+)$")
_ENGINE_ERR_RE = re.compile(
    r"(?:\bERROR\b|\bCRITICAL\b|\bFAIL(?:ED)?\b|\[Error\]|molang|json.*error|particle.*error|syntaxerror)",
    re.IGNORECASE,
)


def _strip_log_prefix(line: str) -> str:
    return _LEADING_LOG_PREFIX_RE.sub("", line, count=1)


def parse_log_errors(
    source: str = "modpc_error",
    max_scan_bytes: int = 8 * 1024 * 1024,
    max_items: int = 50,
    log_file_override: Path | None = None,
) -> dict[str, Any]:
    """
    Extract structured Python tracebacks and deduplicated engine/JSON/Molang errors
    from the latest NetEase log file for fast AI self-healing debug loops.
    """
    log_path = Path(log_file_override) if log_file_override else _find_latest_log(source)
    if log_path is None or not log_path.is_file():
        return {
            "ok": False,
            "source": source,
            "error": f"No log file found for source '{source}'",
            "tracebacks": [],
            "errors": [],
        }

    file_size = log_path.stat().st_size
    with log_path.open("rb") as f:
        if file_size > max_scan_bytes:
            f.seek(file_size - max_scan_bytes)
            f.readline()
        lines = [_decode_log_line(ln) for ln in f]

    tracebacks: list[dict[str, Any]] = []
    error_counts: dict[str, dict[str, Any]] = {}

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if _TB_START_RE.search(line):
            frames: list[dict[str, Any]] = []
            raw_block = [line]
            exc_type = "UnknownError"
            exc_msg = ""
            j = i + 1
            while j < n and (j - i) < 80:
                ln = lines[j]
                body = _strip_log_prefix(ln)
                raw_block.append(ln)
                m_frame = _TB_FRAME_RE.search(body)
                if m_frame:
                    frames.append(
                        {
                            "file": m_frame.group(1),
                            "line": int(m_frame.group(2)),
                            "function": (m_frame.group(3) or "<module/syntax>").strip(),
                        }
                    )
                    j += 1
                    continue
                stripped = body.strip()
                m_exc = _EXC_LINE_RE.match(stripped)
                if m_exc:
                    exc_type = m_exc.group(1)
                    exc_msg = (m_exc.group(2) or "").strip()
                    j += 1
                    break
                # Caret indicator line (e.g. "    ^") in SyntaxError or indented source line
                if body.startswith((" ", "\t")) or not stripped or set(stripped) <= {"^", "~"}:
                    j += 1
                    continue
                # Fallback: custom exception with 'CustomExc: message' immediately after frames
                if frames:
                    m_gen = _GENERIC_COLON_EXC_RE.match(stripped)
                    if m_gen:
                        exc_type = m_gen.group(1)
                        exc_msg = m_gen.group(2).strip()
                        j += 1
                        break
                break
            tracebacks.append(
                {
                    "exception_type": exc_type,
                    "message": exc_msg,
                    "last_frame": frames[-1] if frames else None,
                    "frames": frames,
                    "raw": "\n".join(raw_block[-14:]),
                }
            )
            i = j
            continue

        if _ENGINE_ERR_RE.search(line):
            # Normalize leading timestamp for clean deduplication
            sig = re.sub(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s*", "", line).strip()[:240]
            if sig in error_counts:
                error_counts[sig]["count"] += 1
                error_counts[sig]["last_line_no"] = i + 1
            else:
                error_counts[sig] = {
                    "message": sig,
                    "count": 1,
                    "first_line_no": i + 1,
                    "last_line_no": i + 1,
                }
        i += 1

    dedup_errors = sorted(error_counts.values(), key=lambda x: (-x["count"], -x["last_line_no"]))[:max_items]
    return {
        "ok": True,
        "source": source,
        "file": str(log_path),
        "scanned_lines": len(lines),
        "traceback_count": len(tracebacks),
        "tracebacks": tracebacks[-max_items:],
        "unique_error_count": len(error_counts),
        "errors": dedup_errors,
    }
