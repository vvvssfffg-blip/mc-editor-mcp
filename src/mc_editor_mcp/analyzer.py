"""
Cross-Reference Integrity Analyzer & Pack-Wide Search Engine.

Inspired by GitHub-Zero123/mcdk-assistant:
- Traces cross-pack asset chains across behavior_pack & resource_pack:
  * Client entities -> geometry / textures / animations / animation_controllers / render_controllers
  * Attachables -> geometry / textures / animations / render_controllers
  * Custom items & blocks -> item_texture.json / terrain_texture.json -> PNG/TGA files
  * JSON UI -> _ui_defs.json existence, texture paths, circular '@' inheritance check
  * modMain.py -> RegisterSystem(namespace, systemName, clsPath) module & class existence check
- Fuzzy / regex search across filenames and text contents inside a project or MCX64Editor/Res templates.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
from pathlib import Path
from typing import Any

from .workspace import (
    BINARY_FILE_EXTS,
    EXCLUDED_PACK_DIRS,
    EXCLUDED_PACK_EXTS,
    EXCLUDED_PACK_FILES,
    _read_json_safe,
    find_pack_dirs,
    get_default_editor_dir,
)


def _strip_jsonc(text: str) -> str:
    out: list[str] = []
    in_str = False
    esc = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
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


def _load_json_lenient(path: Path) -> Any:
    try:
        raw = path.read_text(encoding="utf-8-sig")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return json.loads(_strip_jsonc(raw))
    except Exception:
        return None


def _texture_exists(tex_path: str, res_packs: list[Path]) -> bool:
    norm = tex_path.replace("\\", "/").lstrip("/")
    if not norm:
        return True
    candidates = [norm] if norm.endswith((".png", ".tga", ".jpg", ".jpeg")) else [norm + ".png", norm + ".tga"]
    return any((rp / c).is_file() for rp in res_packs for c in candidates)


def _is_likely_vanilla_ref(ref: str) -> bool:
    """Avoid noisy false positives on well-known vanilla Bedrock texture/geometry/animation prefixes."""
    low = ref.replace("\\", "/").lower()
    if low.startswith(("textures/misc/", "textures/models/armor/")):
        return True
    if low.startswith(("textures/entity/", "textures/items/", "textures/blocks/", "textures/ui/", "textures/particle/particles")):
        # Still check custom namespace folder if present like textures/entity/my_mod/...
        parts = low.split("/")
        if len(parts) == 3 and parts[1] in ("items", "blocks", "ui"):
            return True
    if low.startswith(("geometry.humanoid", "geometry.player", "geometry.pig", "geometry.zombie", "geometry.skeleton", "geometry.creeper", "geometry.cow", "geometry.sheep", "geometry.chicken", "geometry.villager", "geometry.arrow", "geometry.item_sprite")):
        return True
    if low.startswith(("controller.render.default", "controller.render.armor", "controller.render.item_default", "controller.render.shield", "controller.render.player", "controller.render.zombie", "controller.render.cow")):
        return True
    if low.startswith(("controller.animation.default_custom_shield.", "controller.animation.shield.", "controller.animation.trident.", "controller.animation.bow.", "controller.animation.crossbow.", "controller.animation.spear.", "controller.animation.player.", "controller.animation.humanoid.")):
        return True
    if low.startswith(("animation.humanoid.", "animation.common.", "animation.player.", "animation.quadruped.", "animation.shield.", "animation.trident.", "animation.spyglass.", "animation.bow.", "animation.crossbow.", "animation.spear.")):
        return True
    return False


def _collect_resource_symbols(res_packs: list[Path]) -> dict[str, set[str]]:
    geometries: set[str] = set()
    animations: set[str] = set()
    anim_controllers: set[str] = set()
    render_controllers: set[str] = set()
    item_tex_keys: set[str] = set()
    terrain_tex_keys: set[str] = set()
    sound_keys: set[str] = set()

    for rp in res_packs:
        # Models / geometries
        models_dir = rp / "models"
        if models_dir.is_dir():
            for f in models_dir.rglob("*.json"):
                data = _load_json_lenient(f)
                if not isinstance(data, dict):
                    continue
                if isinstance(data.get("minecraft:geometry"), list):
                    for g in data["minecraft:geometry"]:
                        if isinstance(g, dict):
                            gid = g.get("description", {}).get("identifier")
                            if gid:
                                geometries.add(str(gid))
                for k in data.keys():
                    ks = str(k)
                    if ks.startswith("geometry."):
                        # Support legacy 1.8/1.10 inheritance keys like 'geometry.my_mob:geometry.humanoid'
                        geometries.add(ks.split(":", 1)[0])

        # Animations
        anim_dir = rp / "animations"
        if anim_dir.is_dir():
            for f in anim_dir.rglob("*.json"):
                data = _load_json_lenient(f)
                if isinstance(data, dict) and isinstance(data.get("animations"), dict):
                    animations.update(str(k) for k in data["animations"].keys())

        # Animation controllers
        ac_dir = rp / "animation_controllers"
        if ac_dir.is_dir():
            for f in ac_dir.rglob("*.json"):
                data = _load_json_lenient(f)
                if isinstance(data, dict) and isinstance(data.get("animation_controllers"), dict):
                    anim_controllers.update(str(k) for k in data["animation_controllers"].keys())

        # Render controllers
        rc_dir = rp / "render_controllers"
        if rc_dir.is_dir():
            for f in rc_dir.rglob("*.json"):
                data = _load_json_lenient(f)
                if isinstance(data, dict) and isinstance(data.get("render_controllers"), dict):
                    render_controllers.update(str(k) for k in data["render_controllers"].keys())

        # Texture atlases
        itex = _load_json_lenient(rp / "textures" / "item_texture.json")
        if isinstance(itex, dict) and isinstance(itex.get("texture_data"), dict):
            item_tex_keys.update(str(k) for k in itex["texture_data"].keys())

        ttex = _load_json_lenient(rp / "textures" / "terrain_texture.json")
        if isinstance(ttex, dict) and isinstance(ttex.get("texture_data"), dict):
            terrain_tex_keys.update(str(k) for k in ttex["texture_data"].keys())

        # Sounds
        sdef = _load_json_lenient(rp / "sounds" / "sound_definitions.json")
        if isinstance(sdef, dict):
            sd = sdef.get("sound_definitions") if isinstance(sdef.get("sound_definitions"), dict) else sdef
            sound_keys.update(str(k) for k in sd.keys() if k != "format_version")

    return {
        "geometries": geometries,
        "animations": animations,
        "animation_controllers": anim_controllers,
        "render_controllers": render_controllers,
        "item_textures": item_tex_keys,
        "terrain_textures": terrain_tex_keys,
        "sounds": sound_keys,
    }


_REG_SYS_RE = re.compile(
    r"""\.RegisterSystem\s*\(\s*(['"])([^'"]+)\1\s*,\s*(['"])([^'"]+)\3\s*,\s*(['"])([^'"]+)\5"""
)


def _file_defines_class(target_file: Path, cls_name: str) -> bool:
    """Check whether target_file defines `class <cls_name>` (with Python 2.7 regex fallback)."""
    src = target_file.read_text(encoding="utf-8", errors="replace")
    try:
        mod_tree = ast.parse(src)
        return any(isinstance(n, ast.ClassDef) and n.name == cls_name for n in mod_tree.body)
    except SyntaxError:
        # Valid Python 2.7 scripts (e.g. `print "x"` or `except Exception, e:`) cannot be parsed by Py3 ast
        return re.search(rf"^[ \t]*class[ \t]+{re.escape(cls_name)}\b", src, re.MULTILINE) is not None


def _check_modmain_registrations(beh_packs: list[Path], project_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Scan modMain.py AND any helper registration modules in behavior_pack for RegisterSystem(...) calls
    (supports both direct registration inside modMain.py and decoupled helper registration modules).
    """
    systems: list[dict[str, Any]] = []
    broken: list[dict[str, Any]] = []
    seen_calls: set[tuple[str, int, str]] = set()

    for bp in beh_packs:
        for f in sorted(bp.rglob("*.py")):
            rel_parts = f.relative_to(bp).parts
            if any(part.lower() in EXCLUDED_PACK_DIRS for part in rel_parts):
                continue
            src_text = f.read_text(encoding="utf-8", errors="replace")
            if "RegisterSystem" not in src_text:
                continue
            rel_proj = f.relative_to(project_dir).as_posix()
            reg_calls: list[tuple[int, str, str, str]] = []
            try:
                tree = ast.parse(src_text, filename=rel_proj)
                direct_consts: dict[str, str] = {}
                mod_consts: dict[str, dict[str, str]] = {}

                def _load_mod_consts_under(base: Path, dotted: str) -> dict[str, str] | None:
                    parts_m = [p for p in dotted.split(".") if p]
                    if not parts_m:
                        return None
                    cand_py = base.joinpath(*parts_m).with_suffix(".py")
                    cand_init = base.joinpath(*parts_m, "__init__.py")
                    tf = cand_py if cand_py.is_file() else (cand_init if cand_init.is_file() else None)
                    if tf is None:
                        return None
                    try:
                        mt = ast.parse(tf.read_text(encoding="utf-8", errors="replace"))
                    except SyntaxError:
                        return None
                    out_c: dict[str, str] = {}
                    for st in mt.body:
                        if isinstance(st, ast.Assign) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                            for tgt in st.targets:
                                if isinstance(tgt, ast.Name):
                                    out_c[tgt.id] = st.value.value
                    return out_c

                def _load_mod_consts(dotted: str, level: int = 0) -> dict[str, str] | None:
                    if level > 0:
                        base = f.parent
                        for _ in range(level - 1):
                            base = base.parent
                        return _load_mod_consts_under(base, dotted)
                    res = _load_mod_consts_under(bp, dotted)
                    if res is None:
                        res = _load_mod_consts_under(f.parent, dotted)
                    return res

                for st in tree.body:
                    if isinstance(st, ast.Assign) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                        for tgt in st.targets:
                            if isinstance(tgt, ast.Name):
                                direct_consts[tgt.id] = st.value.value
                    elif isinstance(st, ast.Import):
                        for al in st.names:
                            local = al.asname or al.name.split(".", 1)[0]
                            mc = _load_mod_consts(al.name, 0)
                            if mc is not None:
                                mod_consts[local] = mc
                    elif isinstance(st, ast.ImportFrom):
                        lvl = int(st.level or 0)
                        if st.module:
                            base_c = _load_mod_consts(st.module, lvl)
                            for al in st.names:
                                local = al.asname or al.name
                                sub_c = _load_mod_consts(f"{st.module}.{al.name}", lvl)
                                if sub_c is not None:
                                    mod_consts[local] = sub_c
                                elif base_c is not None and al.name in base_c:
                                    direct_consts[local] = base_c[al.name]
                        elif lvl > 0:
                            for al in st.names:
                                local = al.asname or al.name
                                sub_c = _load_mod_consts(al.name, lvl)
                                if sub_c is not None:
                                    mod_consts[local] = sub_c

                def _resolve_str(expr_node: ast.AST) -> str | None:
                    if isinstance(expr_node, ast.Constant) and isinstance(expr_node.value, str):
                        return expr_node.value
                    if isinstance(expr_node, ast.Name):
                        return direct_consts.get(expr_node.id)
                    if isinstance(expr_node, ast.Attribute) and isinstance(expr_node.value, ast.Name):
                        return mod_consts.get(expr_node.value.id, {}).get(expr_node.attr)
                    return None

                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "RegisterSystem"):
                        continue
                    if len(node.args) < 3:
                        continue
                    cls_val = _resolve_str(node.args[2])
                    if not cls_val:
                        continue
                    ns_val = _resolve_str(node.args[0]) or "<dynamic>"
                    sys_val = _resolve_str(node.args[1]) or "<dynamic>"
                    reg_calls.append((node.lineno, str(ns_val), str(sys_val), cls_val.strip()))
            except SyntaxError:
                # Fallback for valid Python 2.7 files containing `print "..."` etc.
                for idx_ln, ln in enumerate(src_text.splitlines(), start=1):
                    for m in _REG_SYS_RE.finditer(ln):
                        reg_calls.append((idx_ln, m.group(2), m.group(4), m.group(6).strip()))

            for lineno, ns_val, sys_val, cls_path in reg_calls:
                sig = (rel_proj, lineno, cls_path)
                if sig in seen_calls:
                    continue
                seen_calls.add(sig)
                parts = cls_path.split(".")
                if len(parts) < 2:
                    broken.append(
                        {
                            "category": "modmain_system",
                            "source": rel_proj,
                            "line": lineno,
                            "ref": cls_path,
                            "message": f"Invalid RegisterSystem clsPath '{cls_path}' (expected 'pkg.mod.ClassName').",
                        }
                    )
                    continue
                mod_parts, cls_name = parts[:-1], parts[-1]
                mod_file = bp.joinpath(*mod_parts).with_suffix(".py")
                pkg_init = bp.joinpath(*mod_parts, "__init__.py")
                target_file = mod_file if mod_file.is_file() else (pkg_init if pkg_init.is_file() else None)
                exists = target_file is not None
                cls_found = _file_defines_class(target_file, cls_name) if target_file is not None else False

                entry = {
                    "source": rel_proj,
                    "line": lineno,
                    "namespace": ns_val,
                    "system_name": sys_val,
                    "cls_path": cls_path,
                    "module_exists": exists,
                    "class_found": cls_found,
                }
                systems.append(entry)
                if not exists:
                    broken.append(
                        {
                            "category": "modmain_system",
                            "source": rel_proj,
                            "line": lineno,
                            "ref": cls_path,
                            "message": f"RegisterSystem module file not found for '{cls_path}' (expected {mod_file.relative_to(bp).as_posix()}).",
                        }
                    )
                elif not cls_found:
                    broken.append(
                        {
                            "category": "modmain_system",
                            "source": rel_proj,
                            "line": lineno,
                            "ref": cls_path,
                            "message": f"Class '{cls_name}' not found in '{target_file.relative_to(bp).as_posix()}'.",
                        }
                    )
    return systems, broken


def _check_ui_references(res_packs: list[Path], project_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ui_summary: dict[str, Any] = {"ui_defs_count": 0, "screens": [], "namespaces": []}
    broken: list[dict[str, Any]] = []

    def _walk_ui_textures(obj: Any, rel_f: str, ctrl_path: str) -> None:
        if isinstance(obj, dict):
            tex = obj.get("texture")
            if isinstance(tex, str) and tex and not tex.startswith("$") and not _is_likely_vanilla_ref(tex):
                if not _texture_exists(tex, res_packs):
                    broken.append(
                        {
                            "category": "ui_texture",
                            "source": rel_f,
                            "ref": tex,
                            "message": f"UI control '{ctrl_path}' references missing texture '{tex}'.",
                        }
                    )
            nested_ctrls = obj.get("controls")
            if isinstance(nested_ctrls, list):
                for item in nested_ctrls:
                    if isinstance(item, dict):
                        for ck, cv in item.items():
                            _walk_ui_textures(cv, rel_f, f"{ctrl_path}/{ck}")
        elif isinstance(obj, list):
            for item in obj:
                _walk_ui_textures(item, rel_f, ctrl_path)

    for rp in res_packs:
        ui_dir = rp / "ui"
        if not ui_dir.is_dir():
            continue

        # 1. Verify _ui_defs.json entries exist on disk
        defs_file = ui_dir / "_ui_defs.json"
        if defs_file.is_file():
            defs_data = _load_json_lenient(defs_file)
            if isinstance(defs_data, dict) and isinstance(defs_data.get("ui_defs"), list):
                rel_defs = defs_file.relative_to(project_dir).as_posix()
                ui_summary["ui_defs_count"] += len(defs_data["ui_defs"])
                for entry in defs_data["ui_defs"]:
                    if isinstance(entry, str) and not (rp / entry).is_file():
                        broken.append(
                            {
                                "category": "ui_defs",
                                "source": rel_defs,
                                "ref": entry,
                                "message": f"_ui_defs.json references missing UI file '{entry}'.",
                            }
                        )

        # 2. Recursively parse UI json files (including subdirectories like ui/hud/*.json)
        for f in sorted(ui_dir.rglob("*.json")):
            if not f.is_file():
                continue
            if any(part.lower() in EXCLUDED_PACK_DIRS for part in f.relative_to(ui_dir).parts):
                continue
            if f.name in ("_ui_defs.json", "netease_editor_template_namespace.json"):
                continue
            data = _load_json_lenient(f)
            if not isinstance(data, dict):
                continue
            rel_f = f.relative_to(project_dir).as_posix()
            ns = str(data.get("namespace") or f.stem)
            if ns not in ui_summary["namespaces"]:
                ui_summary["namespaces"].append(ns)

            # Build intra-file inheritance graph and recursively check nested textures
            inherits: dict[str, str] = {}
            for key, val in data.items():
                if key == "namespace" or not isinstance(val, dict):
                    continue
                if "@" in key:
                    child_name, parent_ref = key.split("@", 1)
                    if "." not in parent_ref:
                        inherits[child_name] = parent_ref
                    elif parent_ref.startswith(ns + "."):
                        inherits[child_name] = parent_ref.split(".", 1)[1]
                if val.get("type") in ("screen", "panel") and key.split("@", 1)[0] == "main":
                    ui_summary["screens"].append(
                        {"file": rel_f, "namespace": ns, "screen_def": f"{ns}.main", "root_type": val.get("type")}
                    )
                _walk_ui_textures(val, rel_f, key)

            # Cycle detection on intra-file @ inheritance (deduplicated per cycle)
            reported_cycles: set[frozenset[str]] = set()
            for start in sorted(inherits.keys()):
                path_list: list[str] = []
                path_idx: dict[str, int] = {}
                cur: str | None = start
                while cur and cur in inherits:
                    if cur in path_idx:
                        cycle_nodes = path_list[path_idx[cur] :]
                        cycle_sig = frozenset(cycle_nodes)
                        if cycle_sig not in reported_cycles:
                            reported_cycles.add(cycle_sig)
                            cycle_str = " -> ".join(cycle_nodes + [cycle_nodes[0]])
                            broken.append(
                                {
                                    "category": "ui_circular_inherit",
                                    "source": rel_f,
                                    "ref": cycle_str,
                                    "message": f"Circular UI control inheritance detected: {cycle_str}.",
                                }
                            )
                        break
                    path_idx[cur] = len(path_list)
                    path_list.append(cur)
                    cur = inherits.get(cur)

    return ui_summary, broken


def analyze_project_references(project_dir: Path) -> dict[str, Any]:
    """
    Perform a full cross-pack architecture & asset reference chain audit on an MCStudio project.
    """
    packs = find_pack_dirs(project_dir)
    beh_packs = packs["behavior_packs"]
    res_packs = packs["resource_packs"]
    symbols = _collect_resource_symbols(res_packs)

    broken: list[dict[str, Any]] = []
    beh_entities: set[str] = set()
    res_entities: set[str] = set()
    custom_items: set[str] = set()
    custom_blocks: set[str] = set()

    # 1. Behavior pack entities, items, blocks
    for bp in beh_packs:
        for ent_file in sorted((bp / "entities").rglob("*.json")) if (bp / "entities").is_dir() else []:
            data = _load_json_lenient(ent_file)
            if isinstance(data, dict):
                ident = data.get("minecraft:entity", {}).get("description", {}).get("identifier")
                if ident:
                    beh_entities.add(str(ident))

        for item_dir_name in ("netease_items_beh", "items"):
            idir = bp / item_dir_name
            if not idir.is_dir():
                continue
            for f in sorted(idir.rglob("*.json")):
                data = _load_json_lenient(f)
                if isinstance(data, dict):
                    ident = data.get("minecraft:item", {}).get("description", {}).get("identifier")
                    if ident:
                        custom_items.add(str(ident))

        for blk_dir_name in ("netease_blocks", "blocks"):
            bdir = bp / blk_dir_name
            if not bdir.is_dir():
                continue
            for f in sorted(bdir.rglob("*.json")):
                data = _load_json_lenient(f)
                if isinstance(data, dict):
                    ident = data.get("minecraft:block", {}).get("description", {}).get("identifier")
                    if ident:
                        custom_blocks.add(str(ident))

    # 2. Resource pack client entities & attachables cross-reference chains
    for rp in res_packs:
        # Verify item_texture.json & terrain_texture.json point to real files
        for atlas_rel in ("textures/item_texture.json", "textures/terrain_texture.json"):
            atlas_path = rp / atlas_rel
            atlas = _load_json_lenient(atlas_path)
            if isinstance(atlas, dict) and isinstance(atlas.get("texture_data"), dict):
                src_label = atlas_path.relative_to(project_dir).as_posix()
                for key, entry in atlas["texture_data"].items():
                    if not isinstance(entry, dict):
                        continue
                    texs = entry.get("textures")
                    tex_list = [texs] if isinstance(texs, str) else (texs if isinstance(texs, list) else [])
                    for t in tex_list:
                        t_path = t.get("path") if isinstance(t, dict) else t
                        if isinstance(t_path, str) and t_path and not _is_likely_vanilla_ref(t_path):
                            if not _texture_exists(t_path, res_packs):
                                broken.append(
                                    {
                                        "category": "atlas_texture",
                                        "source": src_label,
                                        "ref": f"{key} -> {t_path}",
                                        "message": f"Atlas entry '{key}' references missing texture '{t_path}'.",
                                    }
                                )

        # Check custom resource items referencing item_texture keys (even when item_texture.json is missing/empty!)
        res_items_dir = rp / "netease_items_res"
        if res_items_dir.is_dir():
            for f in sorted(res_items_dir.rglob("*.json")):
                data = _load_json_lenient(f)
                if not isinstance(data, dict):
                    continue
                raw_icon = data.get("minecraft:item", {}).get("components", {}).get("minecraft:icon")
                icon = raw_icon.get("texture") if isinstance(raw_icon, dict) else raw_icon
                if isinstance(icon, str) and icon and icon not in symbols["item_textures"]:
                    # Allow vanilla item keys only when texture actually looks vanilla (single simple token with no mod prefix)
                    if ":" in icon or not _is_likely_vanilla_ref("textures/items/" + icon):
                        broken.append(
                            {
                                "category": "item_icon",
                                "source": f.relative_to(project_dir).as_posix(),
                                "ref": icon,
                                "message": f"Item icon '{icon}' not found in textures/item_texture.json.",
                            }
                        )

        # Client entities (support both singular 'entity' and plural 'entities') & attachables
        for folder_name, cat_prefix, root_key in (
            ("entity", "entity", "minecraft:client_entity"),
            ("entities", "entity", "minecraft:client_entity"),
            ("attachables", "attachables", "minecraft:attachable"),
        ):
            cdir = rp / folder_name
            if not cdir.is_dir():
                continue
            for f in sorted(cdir.rglob("*.json")):
                data = _load_json_lenient(f)
                if not isinstance(data, dict) or root_key not in data:
                    continue
                src_label = f.relative_to(project_dir).as_posix()
                desc = data[root_key].get("description", {})
                if not isinstance(desc, dict):
                    continue
                ident = desc.get("identifier")
                if cat_prefix == "entity" and ident:
                    res_entities.add(str(ident))

                # Geometry refs
                for g_alias, g_id in (desc.get("geometry") or {}).items():
                    if isinstance(g_id, str) and g_id and not _is_likely_vanilla_ref(g_id):
                        if g_id not in symbols["geometries"]:
                            broken.append(
                                {
                                    "category": f"{cat_prefix}_geometry",
                                    "source": src_label,
                                    "ref": f"{g_alias}={g_id}",
                                    "message": f"Missing geometry '{g_id}' in resource_pack/models/.",
                                }
                            )

                # Texture refs
                for t_alias, t_path in (desc.get("textures") or {}).items():
                    if isinstance(t_path, str) and t_path and not _is_likely_vanilla_ref(t_path):
                        if not _texture_exists(t_path, res_packs):
                            broken.append(
                                {
                                    "category": f"{cat_prefix}_texture",
                                    "source": src_label,
                                    "ref": f"{t_alias}={t_path}",
                                    "message": f"Missing texture '{t_path}' in resource_pack/textures/.",
                                }
                            )

                # Animation & controller refs
                for a_alias, a_id in (desc.get("animations") or {}).items():
                    if not isinstance(a_id, str) or not a_id or _is_likely_vanilla_ref(a_id):
                        continue
                    if a_id.startswith("controller.animation."):
                        if a_id not in symbols["animation_controllers"]:
                            broken.append(
                                {
                                    "category": f"{cat_prefix}_anim_controller",
                                    "source": src_label,
                                    "ref": f"{a_alias}={a_id}",
                                    "message": f"Missing animation controller '{a_id}' in animation_controllers/.",
                                }
                            )
                    elif a_id not in symbols["animations"]:
                        broken.append(
                            {
                                "category": f"{cat_prefix}_animation",
                                "source": src_label,
                                "ref": f"{a_alias}={a_id}",
                                "message": f"Missing animation '{a_id}' in animations/.",
                            }
                        )

                # Render controllers
                for rc in desc.get("render_controllers") or []:
                    rc_id = rc if isinstance(rc, str) else (next(iter(rc.keys()), "") if isinstance(rc, dict) else "")
                    if rc_id and not _is_likely_vanilla_ref(rc_id) and rc_id not in symbols["render_controllers"]:
                        broken.append(
                            {
                                "category": f"{cat_prefix}_render_controller",
                                "source": src_label,
                                "ref": rc_id,
                                "message": f"Missing render controller '{rc_id}' in render_controllers/.",
                            }
                        )

    # 3. Behavior <-> Resource entity pairing check (only for custom non-minecraft namespaces)
    for eid in sorted(beh_entities):
        if not eid.startswith("minecraft:") and eid not in res_entities:
            broken.append(
                {
                    "category": "entity_missing_client_def",
                    "source": "behavior_pack/entities",
                    "ref": eid,
                    "message": f"Custom behavior entity '{eid}' has no matching client_entity JSON in resource_pack/entity/.",
                }
            )

    # 4. modMain.py RegisterSystem checks
    modmain_systems, modmain_broken = _check_modmain_registrations(beh_packs, project_dir)
    broken.extend(modmain_broken)

    # 5. UI checks
    ui_summary, ui_broken = _check_ui_references(res_packs, project_dir)
    broken.extend(ui_broken)

    return {
        "ok": len(broken) == 0,
        "broken_ref_count": len(broken),
        "broken_references": broken,
        "summary": {
            "behavior_entities": sorted(beh_entities),
            "client_entities": sorted(res_entities),
            "custom_items": sorted(custom_items),
            "custom_blocks": sorted(custom_blocks),
            "geometries_count": len(symbols["geometries"]),
            "animations_count": len(symbols["animations"]),
            "animation_controllers_count": len(symbols["animation_controllers"]),
            "render_controllers_count": len(symbols["render_controllers"]),
            "item_textures_count": len(symbols["item_textures"]),
            "terrain_textures_count": len(symbols["terrain_textures"]),
            "sound_definitions_count": len(symbols["sounds"]),
            "registered_systems": modmain_systems,
            "ui": ui_summary,
        },
    }


def search_project_files(
    query: str,
    project_dir: Path | None = None,
    scope: str = "project",
    regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "*",
    max_matches: int = 80,
) -> dict[str, Any]:
    """
    Search filenames and text contents across a project's packs OR official MC_Editor templates:
    - scope='project' (requires project_dir): project's behavior & resource packs
    - scope='editor_res': MCX64Editor/Res + Game/data/{resource_packs,behavior_packs}/vanilla
    - scope='vanilla': Game/data/{resource_packs,behavior_packs}/vanilla only (fast lookup for vanilla materials/entities)
    """
    if not query:
        raise ValueError("query must not be empty")

    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = re.compile(query if regex else re.escape(query), flags)

    roots: list[tuple[str, Path]] = []
    if scope in ("editor_res", "vanilla"):
        ed_dir = get_default_editor_dir()
        if scope == "editor_res":
            res_root = ed_dir / "Res"
            if res_root.is_dir():
                roots.append(("editor_res", res_root))
        vanilla_res = ed_dir / "Game" / "data" / "resource_packs" / "vanilla"
        vanilla_beh = ed_dir / "Game" / "data" / "behavior_packs" / "vanilla"
        if vanilla_res.is_dir():
            roots.append(("vanilla_res", vanilla_res))
        if vanilla_beh.is_dir():
            roots.append(("vanilla_beh", vanilla_beh))
        if not roots:
            raise FileNotFoundError(f"No editor template/vanilla directories found under: {ed_dir}")
    else:
        if project_dir is None:
            raise ValueError("project_dir is required when scope='project'")
        packs = find_pack_dirs(project_dir)
        for p in packs["behavior_packs"]:
            roots.append(("behavior", p))
        for p in packs["resource_packs"]:
            roots.append(("resource", p))

    filename_matches: list[dict[str, Any]] = []
    content_matches: list[dict[str, Any]] = []
    fast_ascii_bytes: bytes | None = None
    if not regex and query.isascii():
        fast_ascii_bytes = query.encode("ascii") if case_sensitive else query.lower().encode("ascii")

    proj_root_str = str(project_dir) if (scope == "project" and project_dir is not None) else None

    for kind, root in roots:
        if len(filename_matches) >= max_matches and len(content_matches) >= max_matches:
            break
        root_str = str(root)
        for dirpath, dirnames, filenames in os.walk(root_str):
            dirnames[:] = [d for d in sorted(dirnames) if d.lower() not in EXCLUDED_PACK_DIRS]
            if len(filename_matches) >= max_matches and len(content_matches) >= max_matches:
                break
            base_for_rel = proj_root_str if proj_root_str is not None else root_str
            rel_dir = os.path.relpath(dirpath, base_for_rel).replace("\\", "/")
            if rel_dir == ".":
                rel_dir = ""

            for fname in sorted(filenames):
                if len(filename_matches) >= max_matches and len(content_matches) >= max_matches:
                    break
                if file_glob != "*" and not fnmatch.fnmatch(fname, file_glob):
                    continue
                low_name = fname.lower()
                if low_name in EXCLUDED_PACK_FILES:
                    continue
                _, ext = os.path.splitext(low_name)
                if ext in EXCLUDED_PACK_EXTS:
                    continue

                rel_str = f"{rel_dir}/{fname}" if rel_dir else fname
                if len(filename_matches) < max_matches and pattern.search(rel_str):
                    filename_matches.append({"kind": kind, "file": rel_str})

                if ext in BINARY_FILE_EXTS or len(content_matches) >= max_matches:
                    continue

                full_path = os.path.join(dirpath, fname)
                try:
                    with open(full_path, "rb") as fh:
                        raw = fh.read(2 * 1024 * 1024 + 1)
                    if len(raw) > 2 * 1024 * 1024 or b"\x00" in raw[:4096]:
                        continue
                    if fast_ascii_bytes is not None:
                        hay = raw if case_sensitive else raw.lower()
                        if fast_ascii_bytes not in hay:
                            continue
                    text = raw.decode("utf-8", errors="replace")
                except OSError:
                    continue
                for idx, line in enumerate(text.splitlines(), start=1):
                    if pattern.search(line):
                        content_matches.append(
                            {
                                "kind": kind,
                                "file": rel_str,
                                "line": idx,
                                "snippet": line.strip()[:220],
                            }
                        )
                        if len(content_matches) >= max_matches:
                            break

    return {
        "ok": True,
        "scope": scope,
        "query": query,
        "filename_match_count": len(filename_matches),
        "content_match_count": len(content_matches),
        "filename_matches": filename_matches,
        "content_matches": content_matches,
    }
