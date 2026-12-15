"""
MCStudio Workspace Manager, Safe File/Pack Editor, UI Screen Creator, Version Bumper & Packager.

Fixes applied:
- Windows Junction check runs on RAW unresolved paths BEFORE .resolve() (fixes bypass #6)
- EXCLUDED_PACK_DIRS matched against relative pack path parts, never parent ancestor folders (fixes #8)
- create_ui_screen_json preserves existing _ui_defs.json safely, uses panel root for is_hud=True and
  should_steal_mouse=False for menu screens, and properly mounts custom controls (fixes #14)
- bump_pack_versions updates manifest dependencies[*].version, rejects bool/invalid bump (fixes #15)
- package_upload_zip tracks real version even when < [1,0,0], excludes .zip, detects/cleans old zips (fixes #15)
- find_pack_dirs identifies packs via manifest.json modules[*].type without mis-filtering names (fixes #16)
- read_pack_file detects binary files cleanly instead of returning UTF-8 replacement garbage (fixes #22)
"""

from __future__ import annotations

import ctypes
import difflib
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any


DEFAULT_WORK_ROOT = Path(os.environ.get("MCSTUDIO_WORK_ROOT", r"E:\MCStudioDownload\work"))
DEFAULT_EDITOR_DIR = Path(os.environ.get("MCSTUDIO_EDITOR_DIR", r"E:\MCStudioDownload\MCX64Editor"))
DEFAULT_STUDIO_DIR = Path(os.environ.get("MCSTUDIO_INSTALL_DIR", r"E:\MC\MCStudio"))


def get_default_work_root() -> Path:
    env = os.environ.get("MCSTUDIO_WORK_ROOT")
    return Path(env) if env else DEFAULT_WORK_ROOT


def get_default_editor_dir() -> Path:
    env = os.environ.get("MCSTUDIO_EDITOR_DIR")
    return Path(env) if env else DEFAULT_EDITOR_DIR


def get_default_studio_dir() -> Path:
    env = os.environ.get("MCSTUDIO_INSTALL_DIR")
    return Path(env) if env else DEFAULT_STUDIO_DIR

EXCLUDED_PACK_DIRS = {"__pycache__", ".git", ".svn", ".idea", ".vscode", ".mcs", "db"}
EXCLUDED_PACK_FILES = {
    ".ds_store",
    "thumbs.db",
    "desktop.ini",
    "studio.json",
    "work.mcscfg",
    "level.dat",
    "level.dat_old",
    "levelname.txt",
    "world_icon.jpeg",
}
EXCLUDED_PACK_EXTS = {".pyc", ".pyo", ".bak", ".tmp", ".log", ".zip"}
BINARY_FILE_EXTS = {
    ".png", ".jpg", ".jpeg", ".tga", ".bmp", ".gif", ".webp", ".ico",
    ".ogg", ".wav", ".mp3", ".fsb", ".fbx", ".glb", ".gltf", ".blend", ".blend1",
    ".zip", ".7z", ".rar", ".mep", ".mcpack", ".mcaddon", ".mcworld",
    ".dat", ".ldb", ".exe", ".dll", ".pyd", ".pyc", ".pyo", ".pdb",
}


class WorkspaceSecurityError(PermissionError):
    """Raised when a path escapes the project root or hits a protected junction."""


_KERNEL32_WIN = None
if os.name == "nt":
    _KERNEL32_WIN = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32_WIN.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
    _KERNEL32_WIN.GetFileAttributesW.restype = ctypes.c_uint32
    _KERNEL32_WIN.GetLongPathNameW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    _KERNEL32_WIN.GetLongPathNameW.restype = ctypes.c_uint32


def is_windows_reparse_point(path: Path) -> bool:
    if os.name != "nt" or _KERNEL32_WIN is None:
        return path.is_symlink()
    FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
    INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
    attrs = _KERNEL32_WIN.GetFileAttributesW(str(path))
    if attrs == INVALID_FILE_ATTRIBUTES:
        return False
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def _expand_short_path_without_resolving(abs_raw: Path) -> str:
    """Expand Windows 8.3 short names (e.g. MINECR~1) WITHOUT resolving junctions/symlinks."""
    s = str(abs_raw)
    if os.name != "nt" or _KERNEL32_WIN is None:
        return s

    def _get_long(p_str: str) -> str | None:
        buf = ctypes.create_unicode_buffer(32768)
        n = _KERNEL32_WIN.GetLongPathNameW(p_str, buf, len(buf))
        if 0 < n < len(buf):
            return buf.value
        return None

    direct = _get_long(s)
    if direct:
        return direct
    # If the full leaf doesn't exist yet, expand the deepest existing ancestor + append suffix
    tail_parts: list[str] = []
    cur = abs_raw
    while True:
        parent = cur.parent
        if parent == cur:
            return s
        tail_parts.append(cur.name)
        cur = parent
        expanded = _get_long(str(cur))
        if expanded:
            return str(Path(expanded).joinpath(*reversed(tail_parts)))


def assert_not_protected_mc_junction(raw_path: Path) -> None:
    """
    Check the UNRESOLVED path (expanding 8.3 short names without dereferencing junctions)
    and its unresolved ancestors to block destructive access to MinecraftPE_Netease /
    MinecraftPE_Netease_Editor Windows Junctions. Must be called BEFORE Path.resolve()!
    """
    abs_raw = Path(os.path.abspath(str(raw_path)))
    expanded = _expand_short_path_without_resolving(abs_raw)
    candidates_norm = [
        str(abs_raw).replace("/", "\\").lower(),
        expanded.replace("/", "\\").lower(),
    ]
    is_netease_target = any(
        "minecraftpe_netease" in norm and ("minecraftworlds" in norm or "games\\com.netease" in norm)
        for norm in candidates_norm
    )
    if is_netease_target:
        check_paths = [abs_raw, Path(expanded)]
        for cp in check_paths:
            if is_windows_reparse_point(cp) or any(
                is_windows_reparse_point(p)
                for p in cp.parents
                if "minecraftpe_netease" in _expand_short_path_without_resolving(p).lower()
            ):
                raise WorkspaceSecurityError(
                    f"Refused operation on protected MCStudio Windows Junction path: {abs_raw}. "
                    "Edit source files directly in the MCStudio workspace directory instead."
                )


def safe_resolve_inside(root: Path, rel_path: str) -> Path:
    # 1. Check unresolved raw paths BEFORE .resolve() resolves Windows junctions
    assert_not_protected_mc_junction(root)
    raw_joined = Path(os.path.abspath(str(root))) / rel_path
    assert_not_protected_mc_junction(raw_joined)

    # 2. Enforce strict containment inside root
    root_resolved = root.resolve()
    candidate = (root_resolved / rel_path).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise WorkspaceSecurityError(
            f"Path traversal blocked: '{rel_path}' resolves outside project root '{root_resolved}'"
        ) from exc
    return candidate


def _read_json_safe(path: Path) -> dict[str, Any] | list[Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _strip_json_line_comments(text: str) -> str:
    """Strip // line comments and /* ... */ block comments outside string literals (JSONC)."""
    out: list[str] = []
    in_str = False
    escape = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
        else:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "/":
                while i < n and text[i] not in ("\r", "\n"):
                    i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    if text[i] in ("\r", "\n"):
                        out.append(text[i])
                    i += 1
                i = min(n, i + 2)
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def _classify_pack_dir(pack_dir: Path, fallback_kind: str | None = None) -> str | None:
    """Classify a directory as 'behavior' or 'resource' primarily via manifest.json modules[*].type."""
    mf = pack_dir / "manifest.json"
    if not mf.is_file():
        mf = pack_dir / "pack_manifest.json"
    data = _read_json_safe(mf)
    if isinstance(data, dict):
        modules = data.get("modules")
        if isinstance(modules, list):
            for mod in modules:
                if isinstance(mod, dict):
                    mtype = str(mod.get("type") or "").lower()
                    if mtype in ("data", "script", "javascript"):
                        return "behavior"
                    if mtype in ("resources", "resource", "skin_pack"):
                        return "resource"
    if fallback_kind in ("behavior", "resource"):
        return fallback_kind
    low = pack_dir.name.lower()
    if "behavior" in low or low.endswith("beh") or "behpack" in low:
        return "behavior"
    if "resource" in low or low.endswith("res") or "respack" in low:
        return "resource"
    return None


def find_pack_dirs(project_dir: Path) -> dict[str, list[Path]]:
    """
    Find behavior and resource pack directories in BOTH:
    - AddOn layout: <project>/<pack_dir>/manifest.json (any valid naming, not just behavior_pack_*)
    - Map layout:   <project>/behavior_packs/<pack_dir>, <project>/resource_packs/<pack_dir>
    """
    behavior: list[Path] = []
    resource: list[Path] = []

    def _add(kind: str | None, p: Path) -> None:
        if kind == "behavior" and p not in behavior:
            behavior.append(p)
        elif kind == "resource" and p not in resource:
            resource.append(p)

    # 1. Direct children (AddOn layout)
    for child in sorted(project_dir.iterdir()):
        if not child.is_dir():
            continue
        low = child.name.lower()
        if low in ("behavior_packs", "resource_packs", "db", ".mcs", "__pycache__"):
            continue
        has_manifest = (child / "manifest.json").is_file() or (child / "pack_manifest.json").is_file()
        if has_manifest or low.startswith(("behavior_pack", "resource_pack")):
            _add(_classify_pack_dir(child), child)

    # 2. Map nested directories (trust container folder as fallback, never skip by substring!)
    beh_parent = project_dir / "behavior_packs"
    if beh_parent.is_dir():
        for child in sorted(beh_parent.iterdir()):
            if child.is_dir() and child.name.lower() not in EXCLUDED_PACK_DIRS:
                _add(_classify_pack_dir(child, fallback_kind="behavior"), child)

    res_parent = project_dir / "resource_packs"
    if res_parent.is_dir():
        for child in sorted(res_parent.iterdir()):
            if child.is_dir() and child.name.lower() not in EXCLUDED_PACK_DIRS:
                _add(_classify_pack_dir(child, fallback_kind="resource"), child)

    return {"behavior_packs": behavior, "resource_packs": resource}


def _manifest_summary(pack_dir: Path) -> dict[str, Any]:
    mf_path = pack_dir / "manifest.json"
    if not mf_path.is_file():
        mf_path = pack_dir / "pack_manifest.json"
    data = _read_json_safe(mf_path)
    header = data.get("header", {}) if isinstance(data, dict) else {}
    modules = data.get("modules", []) if isinstance(data, dict) else []
    deps = data.get("dependencies", []) if isinstance(data, dict) else []
    return {
        "name": pack_dir.name,
        "path": str(pack_dir),
        "manifest_file": str(mf_path) if mf_path.is_file() else None,
        "uuid": header.get("uuid"),
        "version": header.get("version"),
        "module_versions": [m.get("version") for m in modules if isinstance(m, dict)],
        "dependencies": [
            {"uuid": d.get("uuid"), "version": d.get("version")}
            for d in deps
            if isinstance(d, dict)
        ],
    }


def list_studio_projects(work_root: Path | None = None, kind: str = "all") -> list[dict[str, Any]]:
    """Discover all local MCStudio AddOn and Map projects."""
    root = Path(work_root) if work_root else get_default_work_root()
    if not root.is_dir():
        return []

    projects: list[dict[str, Any]] = []
    for account_dir in sorted(root.iterdir()):
        if not account_dir.is_dir() or account_dir.name.lower() == "editor":
            continue
        cpp_dir = account_dir / "Cpp"
        if not cpp_dir.is_dir():
            continue
        for ptype in ("AddOn", "Map"):
            if kind != "all" and kind.lower() != ptype.lower():
                continue
            type_dir = cpp_dir / ptype
            if not type_dir.is_dir():
                continue
            for proj_dir in sorted(type_dir.iterdir()):
                if not proj_dir.is_dir():
                    continue
                studio_json = _read_json_safe(proj_dir / "studio.json") or {}
                mcscfg = _read_json_safe(proj_dir / "work.mcscfg") or {}
                packs = find_pack_dirs(proj_dir)
                name = (
                    (mcscfg.get("Name") if isinstance(mcscfg, dict) else None)
                    or (studio_json.get("EditName") if isinstance(studio_json, dict) else None)
                    or proj_dir.name
                )
                updated = (mcscfg.get("UpdateTime") if isinstance(mcscfg, dict) else None) or ""
                try:
                    mtime = proj_dir.stat().st_mtime
                except OSError:
                    mtime = 0.0
                projects.append(
                    {
                        "work_id": proj_dir.name,
                        "name": name,
                        "type": ptype,
                        "account": account_dir.name,
                        "path": str(proj_dir),
                        "namespace": studio_json.get("NameSpace") if isinstance(studio_json, dict) else None,
                        "edit_version": studio_json.get("EditVersion") if isinstance(studio_json, dict) else None,
                        "update_time": updated,
                        "mtime": mtime,
                        "behavior_packs": [_manifest_summary(p) for p in packs["behavior_packs"]],
                        "resource_packs": [_manifest_summary(p) for p in packs["resource_packs"]],
                    }
                )

    projects.sort(key=lambda x: x["mtime"], reverse=True)
    return projects


def resolve_project(project_ref: str, work_root: Path | None = None) -> Path:
    """Resolve a project by path, work_id, or name (blocks protected MCStudio junctions before resolving)."""
    candidate = Path(project_ref)
    if candidate.is_dir():
        assert_not_protected_mc_junction(candidate)
        return candidate.resolve()

    all_projects = list_studio_projects(work_root=work_root)
    for p in all_projects:
        if p["work_id"] == project_ref:
            return Path(p["path"]).resolve()
    for p in all_projects:
        if p["name"] == project_ref:
            return Path(p["path"]).resolve()
    matches = [p for p in all_projects if project_ref.lower() in str(p["name"]).lower()]
    if len(matches) == 1:
        return Path(matches[0]["path"]).resolve()
    if len(matches) > 1:
        names = [f"{m['name']} ({m['work_id']})" for m in matches[:5]]
        raise ValueError(f"Ambiguous project '{project_ref}', matches: {', '.join(names)}")
    raise FileNotFoundError(f"MCStudio project not found: '{project_ref}'")


def get_project_details(project_dir: Path) -> dict[str, Any]:
    studio_json = _read_json_safe(project_dir / "studio.json") or {}
    mcscfg = _read_json_safe(project_dir / "work.mcscfg") or {}
    packs = find_pack_dirs(project_dir)

    def _count_assets(pack_dirs: list[Path]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for pd in pack_dirs:
            for f in pd.rglob("*"):
                if not f.is_file():
                    continue
                rel = f.relative_to(pd)
                if any(part.lower() in EXCLUDED_PACK_DIRS for part in rel.parts):
                    continue
                top = rel.parts[0] if len(rel.parts) > 1 else "_root"
                counts[top] = counts.get(top, 0) + 1
        return counts

    return {
        "work_id": project_dir.name,
        "path": str(project_dir),
        "name": (mcscfg.get("Name") if isinstance(mcscfg, dict) else None)
        or (studio_json.get("EditName") if isinstance(studio_json, dict) else None)
        or project_dir.name,
        "namespace": studio_json.get("NameSpace") if isinstance(studio_json, dict) else None,
        "is_map": bool((project_dir / "level.dat").is_file() or (project_dir / "db").is_dir()),
        "has_studio_json": (project_dir / "studio.json").is_file(),
        "has_work_mcscfg": (project_dir / "work.mcscfg").is_file(),
        "behavior_packs": [_manifest_summary(p) for p in packs["behavior_packs"]],
        "resource_packs": [_manifest_summary(p) for p in packs["resource_packs"]],
        "behavior_asset_counts": _count_assets(packs["behavior_packs"]),
        "resource_asset_counts": _count_assets(packs["resource_packs"]),
        "world_behavior_packs": _read_json_safe(project_dir / "world_behavior_packs.json"),
        "world_resource_packs": _read_json_safe(project_dir / "world_resource_packs.json"),
    }


def list_pack_files(
    project_dir: Path,
    pack_kind: str = "all",
    subpath: str = "",
    pattern: str = "*",
    limit: int = 300,
) -> list[dict[str, Any]]:
    packs = find_pack_dirs(project_dir)
    roots: list[tuple[str, Path]] = []
    if pack_kind in ("all", "behavior"):
        roots.extend(("behavior", p) for p in packs["behavior_packs"])
    if pack_kind in ("all", "resource"):
        roots.extend(("resource", p) for p in packs["resource_packs"])

    results: list[dict[str, Any]] = []
    for kind, pack_dir in roots:
        scan_root = safe_resolve_inside(pack_dir, subpath) if subpath else pack_dir
        if not scan_root.is_dir():
            continue
        for f in sorted(scan_root.rglob(pattern)):
            if not f.is_file():
                continue
            rel_parts = f.relative_to(pack_dir).parts
            if any(part.lower() in EXCLUDED_PACK_DIRS for part in rel_parts):
                continue
            if f.name.lower() in EXCLUDED_PACK_FILES:
                continue
            if f.suffix.lower() in EXCLUDED_PACK_EXTS:
                continue
            rel_proj = f.relative_to(project_dir).as_posix()
            rel_pack = "/".join(rel_parts)
            results.append(
                {
                    "pack_kind": kind,
                    "pack_name": pack_dir.name,
                    "project_rel_path": rel_proj,
                    "pack_rel_path": rel_pack,
                    "size": f.stat().st_size,
                }
            )
            if len(results) >= limit:
                return results
    return results


def read_pack_file(project_dir: Path, rel_path: str, max_chars: int = 120000) -> dict[str, Any]:
    target = safe_resolve_inside(project_dir, rel_path)
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {rel_path}")
    raw = target.read_bytes()
    rel_proj = target.relative_to(project_dir.resolve()).as_posix()

    # Guard against binary files returning megabytes of UTF-8 replacement garbage
    sample = raw[:8192]
    is_binary = target.suffix.lower() in BINARY_FILE_EXTS or (b"\x00" in sample)
    if is_binary:
        return {
            "path": str(target),
            "project_rel_path": rel_proj,
            "size_bytes": len(raw),
            "is_binary": True,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "content": None,
            "note": f"Binary file ({target.suffix or 'unknown'}) skipped text decoding.",
        }

    text = raw.decode("utf-8", errors="replace")
    truncated = len(text) > max_chars
    return {
        "path": str(target),
        "project_rel_path": rel_proj,
        "size_bytes": len(raw),
        "is_binary": False,
        "truncated": truncated,
        "content": text[:max_chars],
    }


def write_pack_file(
    project_dir: Path,
    rel_path: str,
    content: str,
    create_parents: bool = True,
) -> dict[str, Any]:
    assert_not_protected_mc_junction(project_dir)
    target = safe_resolve_inside(project_dir, rel_path)
    if create_parents:
        target.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    target.write_bytes(raw)
    return {
        "ok": True,
        "path": str(target),
        "project_rel_path": target.relative_to(project_dir.resolve()).as_posix(),
        "size_bytes": len(raw),
    }


def patch_pack_file(
    project_dir: Path,
    rel_path: str,
    edits: list[dict[str, Any]],
    dry_run: bool = False,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """
    Apply atomic target-replacement text edits to an existing UTF-8 pack file:
    - Refuses non-UTF-8 files instead of silently corrupting characters with U+FFFD
    - Normalizes CRLF/LF during matching and preserves original line ending on write
    - Locates all non-overlapping edit spans against the original text simultaneously (no serial contamination)
    - Supports expected_sha256 optimistic concurrency check to eliminate TOCTOU races
    """
    assert_not_protected_mc_junction(project_dir)
    target = safe_resolve_inside(project_dir, rel_path)
    if not target.is_file():
        raise FileNotFoundError(f"File not found: {rel_path}")
    raw = target.read_bytes()
    if target.suffix.lower() in BINARY_FILE_EXTS or (b"\x00" in raw[:8192]):
        raise ValueError(f"Cannot text-patch binary file: {rel_path}")
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty list of {target, replacement} objects")

    actual_sha = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and actual_sha != expected_sha256:
        raise ValueError(f"File '{rel_path}' changed concurrently during patch (sha256 mismatch); please retry.")

    has_bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        original_raw = raw[3:].decode("utf-8") if has_bom else raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"File '{rel_path}' is not valid UTF-8 ({exc}); refusing to text-patch to avoid corrupting non-UTF-8 text."
        ) from exc

    uses_crlf = "\r\n" in original_raw
    original = original_raw.replace("\r\n", "\n")

    spans: list[tuple[int, int, str, int]] = []
    applied_counts: list[int] = []

    for idx, edit in enumerate(edits):
        if not isinstance(edit, dict) or "target" not in edit or "replacement" not in edit:
            raise ValueError(f"Edit entry {idx} must contain 'target' and 'replacement'")
        old_s = str(edit["target"]).replace("\r\n", "\n")
        new_s = str(edit["replacement"]).replace("\r\n", "\n")
        replace_all = bool(edit.get("replace_all", False))
        if not old_s:
            raise ValueError(f"Edit entry {idx} has empty 'target'")

        occurrences: list[int] = []
        pos = 0
        while True:
            found = original.find(old_s, pos)
            if found == -1:
                break
            occurrences.append(found)
            pos = found + len(old_s)

        if not occurrences:
            raise ValueError(f"Edit entry {idx} target not found in '{rel_path}'")
        if len(occurrences) > 1 and not replace_all:
            raise ValueError(
                f"Edit entry {idx} matched {len(occurrences)} occurrences in '{rel_path}'. "
                "Provide more surrounding context or set replace_all=True."
            )
        chosen = occurrences if replace_all else [occurrences[0]]
        for start in chosen:
            spans.append((start, start + len(old_s), new_s, idx))
        applied_counts.append(len(chosen))

    # Reject overlapping spans across edits before applying
    spans.sort(key=lambda x: (x[0], x[1]))
    for i in range(1, len(spans)):
        prev_s, prev_e, _, prev_idx = spans[i - 1]
        cur_s, _, _, cur_idx = spans[i]
        if cur_s < prev_e:
            raise ValueError(f"Edit entries {prev_idx} and {cur_idx} overlap in '{rel_path}'; combine them into one edit.")

    pieces: list[str] = []
    cursor = 0
    for start, end, repl, _ in spans:
        pieces.append(original[cursor:start])
        pieces.append(repl)
        cursor = end
    pieces.append(original[cursor:])
    updated_lf = "".join(pieces)

    diff_text = "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            updated_lf.splitlines(keepends=True),
            fromfile=f"before/{rel_path}",
            tofile=f"after/{rel_path}",
            n=2,
        )
    )
    updated_disk_str = updated_lf.replace("\n", "\r\n") if uses_crlf else updated_lf
    out_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + updated_disk_str.encode("utf-8")
    if not dry_run:
        target.write_bytes(out_bytes)

    return {
        "ok": True,
        "dry_run": dry_run,
        "path": str(target),
        "project_rel_path": target.relative_to(project_dir.resolve()).as_posix(),
        "edits_applied": len(edits),
        "replacements": applied_counts,
        "original_sha256": actual_sha,
        "new_content": updated_lf,
        "diff": diff_text,
    }


def create_ui_screen_json(
    project_dir: Path,
    screen_name: str,
    namespace: str | None = None,
    controls: dict[str, Any] | None = None,
    is_hud: bool = False,
) -> dict[str, Any]:
    """
    Create a ModSDK-compliant JSON UI file under resource_pack/ui/<screen_name>.json
    and safely register it in resource_pack/ui/_ui_defs.json.

    - For is_hud=True: uses type="panel" on main (per NetEase CreateUI official docs, avoids occluding other UIs).
    - For is_hud=False: uses type="screen" with should_steal_mouse=False (keeps cursor visible on menus).
    - Refuses to overwrite an existing _ui_defs.json if it cannot be parsed cleanly.
    """
    assert_not_protected_mc_junction(project_dir)
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", screen_name):
        raise ValueError(f"Invalid UI screen_name '{screen_name}'. Use ASCII identifier characters.")

    packs = find_pack_dirs(project_dir)
    if not packs["resource_packs"]:
        raise FileNotFoundError(f"No resource_pack found in project {project_dir}")
    res_pack = packs["resource_packs"][0]
    ui_dir = res_pack / "ui"
    ui_dir.mkdir(parents=True, exist_ok=True)

    ns = namespace or screen_name
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", ns):
        raise ValueError(f"Invalid UI namespace '{ns}'. Use ASCII identifier characters.")
    root_controls_mount: list[dict[str, Any]] = []
    if is_hud:
        main_def: dict[str, Any] = {
            "type": "panel",
            "size": ["100%", "100%"],
            "controls": [
                {"root_panel@%s.root_panel" % ns: {}},
            ],
        }
    else:
        main_def = {
            "type": "screen",
            "absorbs_input": True,
            "is_showing_menu": True,
            "should_steal_mouse": False,
            "render_game_behind": True,
            "render_only_when_topmost": True,
            "controls": [
                {"root_panel@%s.root_panel" % ns: {}},
            ],
        }

    screen_def: dict[str, Any] = {
        "namespace": ns,
        "main": main_def,
    }

    if controls:
        # Collect controls already referenced as children or base templates by another control
        referenced_as_child_or_base: set[str] = set()

        def _collect_refs(obj: Any) -> None:
            if isinstance(obj, dict):
                for ck, cv in obj.items():
                    if "@" in ck:
                        ref_target = ck.split("@", 1)[1]
                        if "." not in ref_target:
                            referenced_as_child_or_base.add(ref_target)
                        elif ref_target.startswith(ns + "."):
                            referenced_as_child_or_base.add(ref_target.split(".", 1)[1])
                    if ck == "controls" and isinstance(cv, list):
                        for item in cv:
                            _collect_refs(item)
                    elif isinstance(cv, (dict, list)):
                        _collect_refs(cv)
            elif isinstance(obj, list):
                for item in obj:
                    _collect_refs(item)

        for k, v in controls.items():
            screen_def[k] = dict(v) if isinstance(v, dict) else v
            if "@" in k:
                parent_ref = k.split("@", 1)[1]
                if "." not in parent_ref:
                    referenced_as_child_or_base.add(parent_ref)
                elif parent_ref.startswith(ns + "."):
                    referenced_as_child_or_base.add(parent_ref.split(".", 1)[1])
            if isinstance(v, dict) and isinstance(v.get("controls"), list):
                _collect_refs(v["controls"])

        for k, v in controls.items():
            if k in ("namespace", "main", "root_panel") or not isinstance(v, dict):
                continue
            ctrl_key = k.split("@", 1)[0]
            if ctrl_key in referenced_as_child_or_base:
                continue
            # Skip abstract templates that rely on unbound '$var' values without defaults
            has_unbound_var = any(
                isinstance(val, str) and val.startswith("$") and f"{val}|default" not in v and val not in v
                for prop_k, val in v.items()
                if not str(prop_k).startswith("$")
            )
            if has_unbound_var:
                continue
            root_controls_mount.append({f"{ctrl_key}@{ns}.{ctrl_key}": {}})

    if isinstance(screen_def.get("root_panel"), dict):
        if root_controls_mount:
            existing_ctrls = screen_def["root_panel"].get("controls")
            if isinstance(existing_ctrls, list):
                screen_def["root_panel"]["controls"] = list(existing_ctrls) + root_controls_mount
            elif existing_ctrls is None:
                screen_def["root_panel"]["controls"] = root_controls_mount
    else:
        screen_def["root_panel"] = {
            "type": "panel",
            "size": ["100%", "100%"],
            "anchor_from": "center",
            "anchor_to": "center",
            "controls": root_controls_mount,
        }

    # Safely parse existing _ui_defs.json BEFORE writing new screen
    ui_defs_path = ui_dir / "_ui_defs.json"
    if ui_defs_path.is_file():
        raw_defs = ui_defs_path.read_text(encoding="utf-8-sig")
        try:
            defs_data = json.loads(raw_defs)
        except json.JSONDecodeError:
            try:
                defs_data = json.loads(_strip_json_line_comments(raw_defs))
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Existing '{ui_defs_path}' contains invalid JSON ({exc}). "
                    "Refusing to overwrite it to prevent losing existing UI screen registrations."
                ) from exc
        if not isinstance(defs_data, dict) or not isinstance(defs_data.get("ui_defs", []), list):
            raise ValueError(f"Existing '{ui_defs_path}' has unexpected schema; expected object with 'ui_defs' list.")
    else:
        defs_data = {"ui_defs": []}

    ui_file = ui_dir / f"{screen_name}.json"
    ui_file.write_text(json.dumps(screen_def, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    ui_defs_list = defs_data.setdefault("ui_defs", [])
    rel_entry = f"ui/{screen_name}.json"
    if rel_entry not in ui_defs_list:
        ui_defs_list.append(rel_entry)
    ui_defs_path.write_text(json.dumps(defs_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "ui_file": str(ui_file),
        "ui_defs_file": str(ui_defs_path),
        "ui_screen_def": f"{ns}.main",
        "root_type": "panel" if is_hud else "screen",
        "registered_entry": rel_entry,
    }


def _parse_version_triplet(hv: Any) -> list[int] | None:
    """Safely parse a 3-element manifest version [major, minor, patch] into ints."""
    if not isinstance(hv, list) or len(hv) != 3:
        return None
    out: list[int] = []
    for x in hv:
        if isinstance(x, bool):
            return None
        if isinstance(x, int):
            if x < 0:
                return None
            out.append(x)
        elif isinstance(x, str) and x.strip().isdigit():
            out.append(int(x.strip()))
        else:
            return None
    return out


def _increment_version(ver: list[int] | None, bump: str = "patch", explicit: list[int] | None = None) -> list[int]:
    if explicit is not None:
        if (
            not isinstance(explicit, list)
            or len(explicit) != 3
            or not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in explicit)
        ):
            raise ValueError("explicit_version must be a 3-integer list [major, minor, patch]")
        return list(explicit)
    if bump not in ("major", "minor", "patch"):
        raise ValueError(f"Invalid bump '{bump}'. Expected 'major', 'minor', or 'patch'.")
    base = list(ver) if isinstance(ver, list) and len(ver) == 3 else [1, 0, 0]
    if bump == "major":
        return [base[0] + 1, 0, 0]
    if bump == "minor":
        return [base[0], base[1] + 1, 0]
    return [base[0], base[1], base[2] + 1]


def sync_world_pack_versions_in_dir(target_dir: Path, uuid_to_ver: dict[str, list[int]]) -> list[str]:
    """
    Safely synchronize world_behavior_packs.json & world_resource_packs.json in a directory
    (e.g. a live MC_Editor runtime level_path) ONLY if neither target_dir nor the JSON file
    is a Windows Junction / reparse point (never touches behavior_packs/ or resource_packs/).
    """
    updated: list[str] = []
    if not uuid_to_ver or not target_dir.is_dir() or is_windows_reparse_point(target_dir):
        return updated
    for world_file in ("world_behavior_packs.json", "world_resource_packs.json"):
        wf = target_dir / world_file
        if not wf.is_file() or is_windows_reparse_point(wf):
            continue
        wdata = _read_json_safe(wf)
        if not isinstance(wdata, list):
            continue
        changed = False
        for entry in wdata:
            if isinstance(entry, dict) and str(entry.get("pack_id")) in uuid_to_ver:
                new_v = list(uuid_to_ver[str(entry["pack_id"])])
                if entry.get("version") != new_v:
                    entry["version"] = new_v
                    changed = True
        if changed:
            wf.write_text(json.dumps(wdata, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
            updated.append(str(wf))
    return updated


def bump_pack_versions(
    project_dir: Path,
    bump: str = "patch",
    explicit_version: list[int] | None = None,
) -> dict[str, Any]:
    """
    Strictly increment header.version, modules[*].version, inter-pack dependencies[*].version,
    and world_behavior_packs.json / world_resource_packs.json (prevents NetEase error 42).
    """
    assert_not_protected_mc_junction(project_dir)
    packs = find_pack_dirs(project_dir)
    all_packs = packs["behavior_packs"] + packs["resource_packs"]
    if not all_packs:
        raise FileNotFoundError(f"No behavior or resource packs found in {project_dir}")

    current_max = [0, 0, 0]
    pack_uuids: set[str] = set()
    for pd in all_packs:
        for fname in ("manifest.json", "pack_manifest.json"):
            mf = pd / fname
            data = _read_json_safe(mf)
            if isinstance(data, dict):
                header = data.get("header", {})
                if isinstance(header, dict):
                    if header.get("uuid"):
                        pack_uuids.add(str(header["uuid"]))
                    hv = _parse_version_triplet(header.get("version"))
                    if hv is not None and hv > current_max:
                        current_max = list(hv)

    new_ver = _increment_version(current_max, bump=bump, explicit=explicit_version)
    if new_ver <= current_max:
        raise ValueError(
            f"New version {new_ver} must be strictly greater than current highest version {current_max} "
            "(NetEase submission rule: prevents error code 42)."
        )

    updated_files: list[str] = []
    uuid_to_ver: dict[str, list[int]] = {}

    for pd in all_packs:
        for fname in ("manifest.json", "pack_manifest.json"):
            mf = pd / fname
            data = _read_json_safe(mf)
            if not isinstance(data, dict):
                continue
            header = data.get("header")
            if isinstance(header, dict):
                header["version"] = list(new_ver)
                if header.get("uuid"):
                    uuid_to_ver[str(header["uuid"])] = list(new_ver)
            modules = data.get("modules")
            if isinstance(modules, list):
                for m in modules:
                    if isinstance(m, dict):
                        m["version"] = list(new_ver)
            deps = data.get("dependencies")
            if isinstance(deps, list):
                for d in deps:
                    if isinstance(d, dict) and str(d.get("uuid")) in pack_uuids:
                        d["version"] = list(new_ver)
            mf.write_text(json.dumps(data, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
            updated_files.append(str(mf))

    for world_file in ("world_behavior_packs.json", "world_resource_packs.json"):
        wf = project_dir / world_file
        wdata = _read_json_safe(wf)
        if isinstance(wdata, list):
            changed = False
            for entry in wdata:
                if isinstance(entry, dict) and str(entry.get("pack_id")) in uuid_to_ver:
                    entry["version"] = list(uuid_to_ver[str(entry["pack_id"])])
                    changed = True
            if changed:
                wf.write_text(json.dumps(wdata, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
                updated_files.append(str(wf))

    return {
        "ok": True,
        "previous_max_version": current_max,
        "new_version": new_ver,
        "uuid_to_version": uuid_to_ver,
        "updated_files": updated_files,
    }


def package_upload_zip(
    project_dir: Path,
    output_dir: Path | None = None,
    archive_prefix: str | None = None,
    clean_old_zips: bool = False,
) -> dict[str, Any]:
    """
    Build a NetEase submission-ready _上传用_vX.Y.Z.zip:
    - Top-level directories are strictly behavior_pack_*/ and resource_pack_*/
    - Forward slashes `/` everywhere
    - Uses exact real manifest version (even when < [1, 0, 0], e.g. [0, 0, 2])
    - Strips junk/cache/nested .zip/map files
    - Reports (and optionally removes) older _上传用_v*.zip archives in output_dir
    - Verifies integrity with zipfile.testzip()
    """
    assert_not_protected_mc_junction(project_dir)
    if output_dir is not None:
        assert_not_protected_mc_junction(Path(output_dir))
    packs = find_pack_dirs(project_dir)
    tagged_packs: list[tuple[str, Path]] = [
        ("behavior", p) for p in packs["behavior_packs"]
    ] + [
        ("resource", p) for p in packs["resource_packs"]
    ]
    if not tagged_packs:
        raise FileNotFoundError(f"No behavior or resource packs found in {project_dir}")

    ver: list[int] | None = None
    for _, pd in tagged_packs:
        data = _read_json_safe(pd / "manifest.json") or _read_json_safe(pd / "pack_manifest.json")
        if isinstance(data, dict):
            hv = _parse_version_triplet(data.get("header", {}).get("version"))
            if hv is not None and (ver is None or hv > ver):
                ver = list(hv)
    if ver is None:
        ver = [1, 0, 0]
    ver_str = ".".join(str(x) for x in ver)

    details = get_project_details(project_dir)
    raw_name = archive_prefix or str(details.get("name") or project_dir.name)
    safe_name = re.sub(r'[<>:"/\\|?*]+', "_", raw_name).strip() or project_dir.name

    out_dir = Path(output_dir).resolve() if output_dir else project_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{safe_name}_上传用_v{ver_str}.zip"

    existing_old = [
        p for p in sorted(out_dir.glob(f"{safe_name}_上传用_v*.zip")) if p.resolve() != zip_path.resolve()
    ]
    removed_old: list[str] = []
    if clean_old_zips:
        for old_p in existing_old:
            try:
                old_p.unlink()
                removed_old.append(str(old_p))
            except OSError:
                pass

    # Ensure unique, NetEase-compliant top-level archive roots (prevents behavior_packs/main vs resource_packs/main collision)
    used_roots: set[str] = set()
    resolved_roots: list[tuple[str, str, Path]] = []
    for kind, pack_dir in tagged_packs:
        prefix = "behavior_pack_" if kind == "behavior" else "resource_pack_"
        low_name = pack_dir.name.lower()
        if (kind == "behavior" and low_name.startswith("behavior_pack")) or (
            kind == "resource" and low_name.startswith("resource_pack")
        ):
            base_root = pack_dir.name
        else:
            base_root = f"{prefix}{pack_dir.name}"
        candidate = base_root
        suffix_idx = 2
        while candidate.lower() in used_roots:
            candidate = f"{base_root}_{suffix_idx}"
            suffix_idx += 1
        used_roots.add(candidate.lower())
        resolved_roots.append((kind, candidate, pack_dir))

    # NetEase Portal Error Code 24 (ResourcePackUnvalid) pre-flight structure checks
    structure_warnings: list[str] = []
    for kind, pack_root_name, pack_dir in resolved_roots:
        if kind == "behavior":
            if not (pack_dir / "entities").is_dir():
                structure_warnings.append(
                    f"NETEASE-ERR24: Behavior pack '{pack_root_name}' lacks an 'entities/' folder "
                    "(NetEase Portal audit Error Code 24 requires 'entities/' in behavior_pack even for script/item-only mods; "
                    "add a non-spawnable placeholder entity JSON)."
                )
        elif kind == "resource":
            if not any((pack_dir / sub).is_dir() for sub in ("textures", "shader", "shaders")):
                structure_warnings.append(
                    f"NETEASE-ERR24: Resource pack '{pack_root_name}' lacks a 'textures/' or 'shader/' folder "
                    "(NetEase Portal audit Error Code 24)."
                )

    def _add_zip_dir(zf_obj: zipfile.ZipFile, arc_dir: str) -> None:
        if not arc_dir.endswith("/"):
            arc_dir += "/"
        zi = zipfile.ZipInfo(arc_dir)
        zi.compress_type = zipfile.ZIP_STORED
        zi.external_attr = (0o40755 << 16) | 0x10
        zf_obj.writestr(zi, b"")

    included_dirs: list[str] = []
    included_files: list[str] = []
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for _kind, pack_root_name, pack_dir in resolved_roots:
            root_dir_arc = f"{pack_root_name}/"
            _add_zip_dir(zf, root_dir_arc)
            included_dirs.append(root_dir_arc)

            all_entries = sorted(pack_dir.rglob("*"))
            for d in all_entries:
                if not d.is_dir():
                    continue
                rel_parts = d.relative_to(pack_dir).parts
                if not rel_parts or any(part.lower() in EXCLUDED_PACK_DIRS for part in rel_parts):
                    continue
                dir_arc = f"{pack_root_name}/{'/'.join(rel_parts)}/"
                _add_zip_dir(zf, dir_arc)
                included_dirs.append(dir_arc)

            for f in all_entries:
                if not f.is_file():
                    continue
                rel_parts = f.relative_to(pack_dir).parts
                if any(part.lower() in EXCLUDED_PACK_DIRS for part in rel_parts):
                    continue
                if f.name.lower() in EXCLUDED_PACK_FILES:
                    continue
                if f.suffix.lower() in EXCLUDED_PACK_EXTS:
                    continue
                arcname = f"{pack_root_name}/{'/'.join(rel_parts)}"
                zf.write(f, arcname=arcname)
                included_files.append(arcname)

    with zipfile.ZipFile(zip_path, "r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            raise RuntimeError(f"Zip integrity check failed on member: {bad_member}")

    return {
        "ok": True,
        "zip_path": str(zip_path),
        "version": ver,
        "pack_roots": [root_name for _, root_name, _ in resolved_roots],
        "dir_count": len(included_dirs),
        "file_count": len(included_files),
        "size_bytes": zip_path.stat().st_size,
        "testzip_passed": True,
        "structure_warnings": structure_warnings,
        "remaining_old_zips": [str(p) for p in existing_old if p.exists()],
        "removed_old_zips": removed_old,
    }
