"""
Project Checkpoints & Unified Diff Engine (lives in MCP server, survives editor restarts).

Fixes applied:
- Strict checkpoint_id regex + safe_resolve_inside guard prevents path traversal (#9)
- EXCLUDED_PACK_DIRS checked on pack-relative path parts instead of full absolute path (#8)
- Refuses cross-project restore with remove_added_files=True unless allow_cross_project=True (#9)
- Runs Windows Junction guard before restoring files (#6)
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from .bridge_client import get_state_root
from .workspace import (
    EXCLUDED_PACK_DIRS,
    EXCLUDED_PACK_EXTS,
    EXCLUDED_PACK_FILES,
    WorkspaceSecurityError,
    assert_not_protected_mc_junction,
    find_pack_dirs,
    safe_resolve_inside,
)

TEXT_DIFF_EXTS = {
    ".py", ".json", ".lang", ".txt", ".md", ".mcfunction",
    ".material", ".vertex", ".fragment", ".glsl", ".hlsl",
}
_CHECKPOINT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def get_checkpoints_dir() -> Path:
    d = get_state_root() / "checkpoints"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _resolve_checkpoint_dir(root: Path, checkpoint_id: str) -> Path:
    if not isinstance(checkpoint_id, str) or not _CHECKPOINT_ID_RE.match(checkpoint_id):
        raise WorkspaceSecurityError(
            f"Invalid checkpoint_id '{checkpoint_id}'. Must match ^[A-Za-z0-9_-]{{1,80}}$."
        )
    return safe_resolve_inside(root, checkpoint_id)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _collect_pack_files(project_dir: Path) -> dict[str, Path]:
    packs = find_pack_dirs(project_dir)
    files: dict[str, Path] = {}
    for pd in packs["behavior_packs"] + packs["resource_packs"]:
        for f in sorted(pd.rglob("*")):
            if not f.is_file():
                continue
            rel_pack_parts = f.relative_to(pd).parts
            if any(part.lower() in EXCLUDED_PACK_DIRS for part in rel_pack_parts):
                continue
            if f.name.lower() in EXCLUDED_PACK_FILES:
                continue
            if f.suffix.lower() in EXCLUDED_PACK_EXTS:
                continue
            rel = f.relative_to(project_dir).as_posix()
            files[rel] = f
    for world_file in ("world_behavior_packs.json", "world_resource_packs.json"):
        wf = project_dir / world_file
        if wf.is_file():
            files[world_file] = wf
    return files


def create_checkpoint(
    project_dir: Path,
    label: str = "",
    checkpoints_root: Path | None = None,
) -> dict[str, Any]:
    assert_not_protected_mc_junction(project_dir)
    root = Path(checkpoints_root) if checkpoints_root else get_checkpoints_dir()
    root.mkdir(parents=True, exist_ok=True)

    ts = time.strftime("%Y%m%d_%H%M%S")
    cp_id = f"{ts}_{uuid.uuid4().hex[:8]}"
    cp_dir = _resolve_checkpoint_dir(root, cp_id)
    files_dir = cp_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    current_files = _collect_pack_files(project_dir)
    manifest_files: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for rel, src in current_files.items():
        dst = safe_resolve_inside(files_dir, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        size = src.stat().st_size
        total_bytes += size
        manifest_files[rel] = {
            "sha256": _sha256_file(src),
            "size": size,
        }

    meta = {
        "checkpoint_id": cp_id,
        "label": label or f"Checkpoint {cp_id}",
        "project_path": str(project_dir.resolve()),
        "work_id": project_dir.name,
        "created_at": time.time(),
        "file_count": len(manifest_files),
        "total_bytes": total_bytes,
        "files": manifest_files,
    }
    (cp_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "ok": True,
        "checkpoint_id": cp_id,
        "label": meta["label"],
        "project_path": meta["project_path"],
        "file_count": meta["file_count"],
        "total_bytes": meta["total_bytes"],
    }


def list_checkpoints(
    project_dir: Path | None = None,
    checkpoints_root: Path | None = None,
) -> list[dict[str, Any]]:
    root = Path(checkpoints_root) if checkpoints_root else get_checkpoints_dir()
    if not root.is_dir():
        return []
    target_path = str(project_dir.resolve()).lower() if project_dir else None

    items: list[dict[str, Any]] = []
    for cp_dir in sorted(root.iterdir(), reverse=True):
        meta_file = cp_dir / "meta.json"
        if not meta_file.is_file():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if target_path and str(meta.get("project_path", "")).lower() != target_path:
            continue
        items.append(
            {
                "checkpoint_id": meta.get("checkpoint_id", cp_dir.name),
                "label": meta.get("label", ""),
                "project_path": meta.get("project_path"),
                "work_id": meta.get("work_id"),
                "created_at": meta.get("created_at"),
                "file_count": meta.get("file_count", 0),
                "total_bytes": meta.get("total_bytes", 0),
            }
        )
    items.sort(key=lambda x: float(x.get("created_at") or 0.0), reverse=True)
    return items


def diff_checkpoint(
    checkpoint_id: str,
    project_dir: Path | None = None,
    include_text_diff: bool = True,
    max_diff_lines: int = 200,
    checkpoints_root: Path | None = None,
) -> dict[str, Any]:
    root = Path(checkpoints_root) if checkpoints_root else get_checkpoints_dir()
    cp_dir = _resolve_checkpoint_dir(root, checkpoint_id)
    meta_file = cp_dir / "meta.json"
    if not meta_file.is_file():
        raise FileNotFoundError(f"Checkpoint not found: {checkpoint_id}")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))

    raw_target = project_dir if project_dir is not None else Path(meta["project_path"])
    assert_not_protected_mc_junction(raw_target)
    target_dir = raw_target.resolve()
    cp_files: dict[str, dict[str, Any]] = meta.get("files", {})
    cur_files = _collect_pack_files(target_dir)

    added = sorted(set(cur_files.keys()) - set(cp_files.keys()))
    removed = sorted(set(cp_files.keys()) - set(cur_files.keys()))
    modified: list[dict[str, Any]] = []

    for rel in sorted(set(cur_files.keys()) & set(cp_files.keys())):
        cur_sha = _sha256_file(cur_files[rel])
        if cur_sha == cp_files[rel]["sha256"]:
            continue
        entry: dict[str, Any] = {
            "file": rel,
            "old_size": cp_files[rel]["size"],
            "new_size": cur_files[rel].stat().st_size,
        }
        if include_text_diff and Path(rel).suffix.lower() in TEXT_DIFF_EXTS:
            old_path = safe_resolve_inside(cp_dir / "files", rel)
            old_lines = old_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            new_lines = cur_files[rel].read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            diff_lines = list(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"checkpoint:{checkpoint_id}/{rel}",
                    tofile=f"current/{rel}",
                    n=2,
                )
            )
            if len(diff_lines) > max_diff_lines:
                entry["diff_truncated"] = True
                diff_lines = diff_lines[:max_diff_lines]
            entry["diff"] = "".join(diff_lines)
        modified.append(entry)

    return {
        "checkpoint_id": checkpoint_id,
        "label": meta.get("label"),
        "project_path": str(target_dir),
        "changed": bool(added or removed or modified),
        "added": added,
        "removed": removed,
        "modified_count": len(modified),
        "modified": modified,
    }


def restore_checkpoint(
    checkpoint_id: str,
    project_dir: Path | None = None,
    remove_added_files: bool = False,
    dry_run: bool = True,
    allow_cross_project: bool = False,
    checkpoints_root: Path | None = None,
) -> dict[str, Any]:
    root = Path(checkpoints_root) if checkpoints_root else get_checkpoints_dir()
    cp_dir = _resolve_checkpoint_dir(root, checkpoint_id)
    meta_file = cp_dir / "meta.json"
    if not meta_file.is_file():
        raise FileNotFoundError(f"Checkpoint not found: {checkpoint_id}")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))

    raw_target = project_dir if project_dir is not None else Path(meta["project_path"])
    assert_not_protected_mc_junction(raw_target)
    target_dir = raw_target.resolve()

    origin_path = Path(meta["project_path"]).resolve()
    if target_dir != origin_path and not allow_cross_project:
        raise WorkspaceSecurityError(
            f"Refused cross-project restore: checkpoint '{checkpoint_id}' belongs to '{origin_path}', "
            f"not '{target_dir}'. Pass allow_cross_project=True explicitly if intentional."
        )

    diff = diff_checkpoint(checkpoint_id, project_dir=target_dir, include_text_diff=False, checkpoints_root=root)
    to_restore = sorted(list(diff["removed"]) + [m["file"] for m in diff["modified"]])
    to_remove = sorted(list(diff["added"])) if remove_added_files else []

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "checkpoint_id": checkpoint_id,
            "project_path": str(target_dir),
            "would_restore": to_restore,
            "would_remove": to_remove,
        }

    restored: list[str] = []
    for rel in to_restore:
        src = safe_resolve_inside(cp_dir / "files", rel)
        dst = safe_resolve_inside(target_dir, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        restored.append(rel)

    removed_done: list[str] = []
    for rel in to_remove:
        dst = safe_resolve_inside(target_dir, rel)
        if dst.is_file():
            dst.unlink()
            removed_done.append(rel)

    return {
        "ok": True,
        "dry_run": False,
        "checkpoint_id": checkpoint_id,
        "project_path": str(target_dir),
        "restored": restored,
        "removed": removed_done,
    }
