"""
MC Editor MCP Server (Model Context Protocol over stdio).

Fixes applied:
- Implemented missing action='set_mode' in editor_world_and_entities (#10)
- Bound work_id=proj_dir.name in studio_write_pack_file & studio_create_ui_screen live refresh,
  and passed verified screen_name to Uluru RefreshUIJson (#5, #20)
- Exposed bgm, mask_mode, mask_materials in editor_genesis_terrain; scale_rule, next_screen,
  need_refresh, project_path in editor_ui_control; preview, class_type, distance (and partial x/y/z
  error check) in editor_camera; width/height in editor_capture_screenshot; addon_path in
  editor_reload_resources and editor_preset_control; clean_old_zips in studio_package_upload_zip;
  allow_cross_project in studio_checkpoint (#5, #9, #15, #20)
- Passed discovered local_modules into validate_python_source on studio_write_pack_file (#7)
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # mcp 1.x compatibility
    from mcp.server.fastmcp import FastMCP as _MCPServer

from .analyzer import analyze_project_references, search_project_files
from .bedrock_nbt import read_bedrock_level_dat
from .bridge_client import BridgeNotConnectedError, BridgeRPCError, EditorBridgeClient
from .checkpoints import create_checkpoint, diff_checkpoint, list_checkpoints, restore_checkpoint
from .logs_and_process import check_plugin_installation, get_process_status, launch_editor_for_project, read_logs
from .playtest import list_playtest_configs, parse_log_errors, update_work_test_settings
from .validator import _discover_local_modules, validate_project, validate_python_source
from .workspace import (
    bump_pack_versions,
    create_ui_screen_json,
    find_pack_dirs,
    get_project_details,
    list_pack_files,
    list_studio_projects,
    package_upload_zip,
    patch_pack_file,
    read_pack_file,
    resolve_project,
    sync_world_pack_versions_in_dir,
    write_pack_file,
)

mcp = _MCPServer(
    "mc-editor-mcp",
    instructions=(
        "MCP server for operating the local NetEase Minecraft Editor (MCStudio / MC_Editor.exe). "
        "Supports both live editor control via the MC_MCP_Bridge plugin (camera, commands, Genesis terrain, "
        "Uluru UI, Preset, Spark VFX/models, screenshots, undo/redo, batch, Sunshine RPC) and direct workspace "
        "management (projects, pack files, checkpoints/diffs, NetEase validation, version bumps, upload zip packaging, logs)."
    ),
)

_bridge = EditorBridgeClient()


def _sanitize_json_values(obj: Any) -> Any:
    if isinstance(obj, float):
        if math.isnan(obj):
            return "NaN"
        if math.isinf(obj):
            return "Infinity" if obj > 0 else "-Infinity"
        return obj
    if isinstance(obj, dict):
        return {k: _sanitize_json_values(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_values(v) for v in obj]
    return obj


def _to_json(data: Any) -> str:
    return json.dumps(_sanitize_json_values(data), ensure_ascii=False, indent=2, default=str, allow_nan=False)


def _call_bridge(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    port: int | None = None,
    work_id: str | None = None,
    timeout: float = 30.0,
    transport: str = "http",
) -> str:
    try:
        res = _bridge.call(
            method,
            params or {},
            port=port,
            work_id=work_id,
            timeout=timeout,
            transport=transport,
        )
        return _to_json({"ok": True, "action": method, "result": res})
    except BridgeNotConnectedError as exc:
        return _to_json(
            {
                "ok": False,
                "connected": False,
                "error": str(exc),
                "plugin_install": check_plugin_installation(),
                "processes": get_process_status(),
            }
        )
    except BridgeRPCError as exc:
        return _to_json(
            {
                "ok": False,
                "connected": True,
                "action": method,
                "error_code": exc.code,
                "error": str(exc),
                "data": exc.data,
            }
        )


# =============================================================================
# A. Live Editor Connection, Status, Windows, Undo & Screenshots
# =============================================================================
@mcp.tool()
def editor_status(
    port: int | None = None,
    work_id: str | None = None,
    verify_health: bool = True,
) -> str:
    """Get running MC_Editor/MCStudio processes, plugin install status, bridge instances, and live editor state."""
    instances = _bridge.list_instances(verify_health=verify_health)
    payload: dict[str, Any] = {
        "plugin_install": check_plugin_installation(),
        "processes": get_process_status(),
        "bridge_instances": instances,
        "live_status": None,
    }
    should_query_live = port is not None
    if not should_query_live and instances:
        if verify_health:
            matching = [i for i in instances if (not work_id or i.get("work_id") == work_id)]
            should_query_live = any(i.get("healthy") is True for i in matching)
            if not should_query_live:
                payload["live_status_error"] = (
                    f"No healthy MC_Editor bridge instance found"
                    + (f" for work_id='{work_id}'" if work_id else "")
                    + " (registered instance(s) failed health probe)."
                )
        else:
            should_query_live = True

    if should_query_live:
        try:
            payload["live_status"] = _bridge.call("get_editor_status", {}, port=port, work_id=work_id, timeout=10.0)
        except Exception as exc:
            payload["live_status_error"] = str(exc)
    return _to_json(payload)


@mcp.tool()
def editor_capabilities(port: int | None = None, work_id: str | None = None, category: str = "") -> str:
    """List MC_MCP_Bridge capabilities and registered live editor action schemas (optionally filtered by category)."""
    try:
        caps = _bridge.call("get_bridge_capabilities", {}, port=port, work_id=work_id)
        actions = _bridge.call("list_actions", {"category": category} if category else {}, port=port, work_id=work_id)
        return _to_json({"ok": True, "capabilities": caps, "actions": actions})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def editor_switch_sub_editor(editor: str, port: int | None = None, work_id: str | None = None) -> str:
    """Switch active sub-editor inside MC_Editor: Map, Addon, Effect (Spark), UI (Uluru), Preset, Logic (Galaxy), or RNGL."""
    return _call_bridge("switch_sub_editor", {"editor": editor}, port=port, work_id=work_id)


@mcp.tool()
def editor_list_windows(
    visible_only: bool = True,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """List open Qt windows, tabbed views, and loaded Sunshine plugins in the live MC_Editor (defaults to visible_only=True to omit hidden menus/frames)."""
    try:
        wins = _bridge.call("list_windows", {"visible_only": visible_only}, port=port, work_id=work_id)
        plugs = _bridge.call("list_plugins", {}, port=port, work_id=work_id)
        return _to_json({"ok": True, "windows": wins, "plugins": plugs})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def editor_save_project(include_ui: bool = False, port: int | None = None, work_id: str | None = None) -> str:
    """Save the open project/map in MC_Editor (set include_ui=True to also save Uluru UI project)."""
    return _call_bridge("save_project", {"include_ui": include_ui}, port=port, work_id=work_id)


@mcp.tool()
def editor_reload_resources(
    target: str = "addon",
    addon_path: str = "",
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """
    Hot-reload resources inside the live MC_Editor. target: 'addon', 'map', 'parts', or 'models'.
    Note: target='addon' refreshes resource/addon caches, while newly added behavior_pack/entities/*.json
    or new Python scripts require target='map' (MC.ReloadMap) to register on the embedded server
    (call editor_save_project first to preserve unsaved terrain changes).
    """
    params: dict[str, Any] = {"target": target}
    if addon_path:
        params["addon_path"] = addon_path
    return _call_bridge("reload_editor_resources", params, port=port, work_id=work_id)


@mcp.tool()
def editor_undo_redo(action: str = "state", scope: str = "auto", port: int | None = None, work_id: str | None = None) -> str:
    """Inspect or trigger Undo/Redo in MC_Editor. action: 'state', 'undo', or 'redo'; scope: 'auto', 'qt', 'preset', 'genesis'."""
    act = action.lower()
    if act == "state":
        return _call_bridge("get_undo_state", {}, port=port, work_id=work_id)
    if act in ("undo", "redo"):
        return _call_bridge(act, {"scope": scope}, port=port, work_id=work_id)
    return _to_json({"ok": False, "error": f"Invalid action '{action}'. Use 'state', 'undo', or 'redo'."})


@mcp.tool()
def editor_capture_screenshot(
    target: str = "viewport",
    output_path: str = "",
    width: int | None = None,
    height: int | None = None,
    return_base64: bool = False,
    focus_first: bool = False,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """Capture a PNG screenshot of the live MC_Editor 'viewport', 'main_window' (uses occlusion-free Qt grab), or engine 'take_picture(width, height)'. Optional focus_first brings MC_Editor to front before capture."""
    params: dict[str, Any] = {"target": target, "return_base64": return_base64, "focus_first": focus_first}
    if output_path:
        params["output_path"] = output_path
    if width is not None:
        params["width"] = width
    if height is not None:
        params["height"] = height
    return _call_bridge("capture_screenshot", params, port=port, work_id=work_id)


@mcp.tool()
def editor_focus_window(port: int | None = None, work_id: str | None = None) -> str:
    """Restore (if minimized) and bring the live MC_Editor main window to the foreground."""
    return _call_bridge("focus_editor_window", {}, port=port, work_id=work_id, timeout=15.0)


@mcp.tool()
def editor_start_playtest(
    mode: str = "debug_cpp",
    enable: bool = True,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """Launch MC_Editor live Playtest / Debug C++ Game session (mode: 'debug_cpp', 'start_game', 'offline', or 'game_mode')."""
    return _call_bridge("start_playtest", {"mode": mode, "enable": enable}, port=port, work_id=work_id)


@mcp.tool()
def editor_audit_models(
    project_path: str = "",
    eps_plane: float = 0.035,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """Audit all Bedrock .geo.json models and .entity.json links in the open project (or project_path) for coplanar Z-fighting flicker, duplicate silhouettes, Box-UV overlaps/OOB, non-integer sizes, ground clipping, and PNG size mismatches."""
    params: dict[str, Any] = {"eps_plane": eps_plane}
    if project_path:
        params["project_path"] = project_path
    return _call_bridge("audit_models", params, port=port, work_id=work_id, timeout=60.0)


@mcp.tool()
def editor_hot_reload_entities(
    textures: list[str] | None = None,
    geometries: list[str] | None = None,
    reload_addon: bool = True,
    reload_map: bool = False,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """Hot-reload modified entity geometries, textures, and addon definitions inside live MC_Editor."""
    params: dict[str, Any] = {"reload_addon": reload_addon, "reload_map": reload_map}
    if textures is not None:
        params["textures"] = textures
    if geometries is not None:
        params["geometries"] = geometries
    return _call_bridge("hot_reload_entities", params, port=port, work_id=work_id, timeout=60.0)


# =============================================================================
# B. Live 3D Scene, Camera, Commands, Entities, Genesis Terrain, UI, Preset, Spark
# =============================================================================
@mcp.tool()
def editor_camera(
    x: float | None = None,
    y: float | None = None,
    z: float | None = None,
    preview: bool = False,
    class_type: str = "",
    distance: float | None = None,
    entity_id: str = "",
    fov: float | None = None,
    fly_speed: float | None = None,
    perspective: int | None = None,
    dimension: int | None = None,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """Move editor camera (x/y/z or entity_id), switch dimension, or set FOV/fly_speed/perspective."""
    coord_vals = (x, y, z)
    if any(v is not None for v in coord_vals) and not all(v is not None for v in coord_vals):
        return _to_json({"ok": False, "error": "x, y, and z must all be provided together when moving camera by coordinates."})

    ops: list[dict[str, Any]] = []
    has_coords = x is not None and y is not None and z is not None
    if dimension is not None and has_coords and not preview:
        # Merge dimension + coordinates into a single atomic ChangeDimension(dim, pos, distance) RPC
        # to avoid MCController.changeDimension()'s async callback overwriting fly_to_position.
        dim_p: dict[str, Any] = {"dimension": dimension, "pos": [x, y, z]}
        if distance is not None:
            dim_p["distance"] = distance
        ops.append({"action": "change_dimension", "params": dim_p})
    else:
        if dimension is not None:
            ops.append({"action": "change_dimension", "params": {"dimension": dimension}})
        if has_coords:
            fly_p: dict[str, Any] = {"x": x, "y": y, "z": z, "preview": preview}
            if class_type:
                fly_p["class_type"] = class_type
            if distance is not None:
                fly_p["distance"] = distance
            ops.append({"action": "fly_to_position", "params": fly_p})
        elif entity_id:
            ops.append({"action": "fly_to_entity", "params": {"entity_id": entity_id}})

    cam_params: dict[str, Any] = {}
    if fov is not None:
        cam_params["fov"] = fov
    if fly_speed is not None:
        cam_params["fly_speed"] = fly_speed
    if perspective is not None:
        cam_params["perspective"] = perspective
    if cam_params:
        ops.append({"action": "set_camera", "params": cam_params})

    if not ops:
        return _call_bridge("get_world_info", {}, port=port, work_id=work_id)
    if len(ops) == 1:
        return _call_bridge(ops[0]["action"], ops[0]["params"], port=port, work_id=work_id)
    return _call_bridge("batch_execute", {"operations": ops, "undo_label": "MCP Camera"}, port=port, work_id=work_id)


@mcp.tool()
def editor_run_command(command: str, use_engine_cmd: bool = False, port: int | None = None, work_id: str | None = None) -> str:
    """Run a Minecraft command inside the embedded MC_Editor game world (e.g. '/time set day', '/tp ...', '/fill ...')."""
    return _call_bridge(
        "run_editor_command",
        {"command": command, "use_engine_cmd": use_engine_cmd},
        port=port,
        work_id=work_id,
    )


@mcp.tool()
def editor_world_and_entities(
    action: str = "world_info",
    identifier: str = "",
    identifiers: list[str] | None = None,
    x: float | None = None,
    y: float | None = None,
    z: float | None = None,
    columns: int = 10,
    spacing: float = 4.0,
    fallback_summon: bool = True,
    entity_ids: list[str] | None = None,
    entity_id: str = "",
    ai_enabled: bool | None = None,
    rule: str = "",
    value: Any = None,
    player_id: str = "",
    level_id: str = "",
    include_custom_blocks: bool = False,
    editor_mode: str = "",
    scene_mode: bool | None = None,
    game_mode: bool | None = None,
    preview_mode: bool | None = None,
    ui_visible: bool | None = None,
    weather_enable: bool | None = None,
    weather_change_enable: bool | None = None,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """
    Query or manipulate entities, world info, game rules, and editor modes in the live editor.
    action: 'world_info', 'create_entity', 'batch_summon', 'delete_entities', 'select_entity', 'set_game_rule', 'set_mode'.
    Note: ai_enabled invokes MC.ControlEntityAI(entity_id, enable) and ALWAYS requires entity_id
    (works with action='select_entity' or with action='set_mode' when entity_id is also provided).
    """
    act = action.lower()
    if act == "world_info":
        p: dict[str, Any] = {"include_custom_blocks": include_custom_blocks}
        if level_id:
            p["level_id"] = level_id
        return _call_bridge("get_world_info", p, port=port, work_id=work_id)
    if act == "create_entity":
        if not identifier or x is None or y is None or z is None:
            return _to_json({"ok": False, "error": "create_entity requires identifier, x, y, z"})
        return _call_bridge(
            "create_entity",
            {"identifier": identifier, "x": x, "y": y, "z": z, "fallback_summon": fallback_summon},
            port=port,
            work_id=work_id,
        )
    if act == "batch_summon":
        if not identifiers:
            return _to_json({"ok": False, "error": "batch_summon requires identifiers array"})
        if x is None or y is None or z is None:
            return _to_json({"ok": False, "error": "batch_summon requires x, y, z"})
        return _call_bridge(
            "batch_summon_entities",
            {"identifiers": identifiers, "x": x, "y": y, "z": z, "columns": columns, "spacing": spacing},
            port=port,
            work_id=work_id,
            timeout=60.0,
        )
    if act == "delete_entities":
        p = {"entity_ids": entity_ids} if entity_ids else {}
        return _call_bridge("delete_entities", p, port=port, work_id=work_id)
    if act == "select_entity":
        params: dict[str, Any] = {}
        if entity_id:
            params["entity_id"] = entity_id
        if ai_enabled is not None:
            params["ai_enabled"] = ai_enabled
        return _call_bridge("select_entity", params, port=port, work_id=work_id)
    if act == "set_game_rule":
        if not rule:
            return _to_json({"ok": False, "error": "set_game_rule requires rule"})
        p = {"rule": rule, "value": value}
        if player_id:
            p["player_id"] = player_id
        return _call_bridge("set_game_rule", p, port=port, work_id=work_id)
    if act == "set_mode":
        mode_params: dict[str, Any] = {}
        if editor_mode:
            mode_params["editor_mode"] = editor_mode
        if scene_mode is not None:
            mode_params["scene_mode"] = scene_mode
        if game_mode is not None:
            mode_params["game_mode"] = game_mode
        if preview_mode is not None:
            mode_params["preview_mode"] = preview_mode
        if ui_visible is not None:
            mode_params["ui_visible"] = ui_visible
        if weather_enable is not None:
            mode_params["weather_enable"] = weather_enable
        if weather_change_enable is not None:
            mode_params["weather_change_enable"] = weather_change_enable

        if ai_enabled is not None:
            if not entity_id:
                return _to_json(
                    {
                        "ok": False,
                        "error": (
                            "ai_enabled calls MC.ControlEntityAI(entity_id, enable) and requires entity_id. "
                            "Provide entity_id (with action='select_entity' or action='set_mode')."
                        ),
                    }
                )
            if not mode_params:
                return _call_bridge(
                    "select_entity",
                    {"entity_id": entity_id, "ai_enabled": ai_enabled},
                    port=port,
                    work_id=work_id,
                )
            return _call_bridge(
                "batch_execute",
                {
                    "operations": [
                        {"action": "set_editor_mode", "params": mode_params},
                        {"action": "select_entity", "params": {"entity_id": entity_id, "ai_enabled": ai_enabled}},
                    ],
                    "undo_label": "MCP Mode & Entity AI",
                },
                port=port,
                work_id=work_id,
            )

        if not mode_params:
            return _to_json(
                {
                    "ok": False,
                    "error": (
                        "set_mode requires at least one mode parameter "
                        "(editor_mode, scene_mode, game_mode, preview_mode, ui_visible, weather_enable, weather_change_enable)."
                    ),
                }
            )
        return _call_bridge("set_editor_mode", mode_params, port=port, work_id=work_id)
    return _to_json({"ok": False, "error": f"Unknown action '{action}'"})


@mcp.tool()
def editor_genesis_terrain(
    action: str,
    pos1: list[int] | None = None,
    pos2: list[int] | None = None,
    operation_mode: str = "",
    material: Any = None,
    night_vision: bool | None = None,
    barrier: bool | None = None,
    bgm: bool | None = None,
    mask_enable: bool | None = None,
    mask_mode: Any = None,
    mask_materials: Any = None,
    args: list[Any] | None = None,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """
    Operate Genesis Map/Terrain Editor inside MC_Editor.
    action: 'select_area', 'set_tool', 'fill', 'replace', 'copy', 'paste', 'offset', 'pile',
            'destroy', 'confirm', 'reset', 'cancel_select', 'stat_blocks', 'undo', 'redo'.
    Notes:
    - select_area(pos1, pos2) polls Genesis.GetCurBoxData() until selection bounds settle so batch_execute Fill/Confirm stays ordered.
    - fill args format: [[{"id": "minecraft:quartz_block", "auxid": 0, "percent": 100, "weight": 100}]]
      (shorthand ["minecraft:quartz_block"] or [{"name": ..., "aux": 0}] is also auto-normalized).
    """
    act = action.lower()
    if act == "select_area":
        p: dict[str, Any] = {}
        if pos1 is not None or pos2 is not None:
            if not pos1 or not pos2 or len(pos1) != 3 or len(pos2) != 3:
                return _to_json({"ok": False, "error": "When providing bounds, select_area requires pos1=[x,y,z] and pos2=[x,y,z]"})
            p["pos1"] = pos1
            p["pos2"] = pos2
        return _call_bridge("genesis_select_area", p, port=port, work_id=work_id)
    if act == "set_tool":
        p = {}
        if operation_mode:
            p["operation_mode"] = operation_mode
        if material is not None:
            p["material"] = material
        if night_vision is not None:
            p["night_vision"] = night_vision
        if barrier is not None:
            p["barrier"] = barrier
        if bgm is not None:
            p["bgm"] = bgm
        if mask_enable is not None:
            p["mask_enable"] = mask_enable
        if mask_mode is not None:
            p["mask_mode"] = mask_mode
        if mask_materials is not None:
            p["mask_materials"] = mask_materials
        return _call_bridge("genesis_set_tool", p, port=port, work_id=work_id)
    return _call_bridge("genesis_edit_blocks", {"op": act, "args": args or []}, port=port, work_id=work_id)


@mcp.tool()
def editor_ui_control(
    action: str = "state",
    screen_name: str = "",
    next_screen: str = "",
    control_path: str = "",
    need_refresh: bool = True,
    project_path: str = "",
    max_depth: int = 8,
    width: int | None = None,
    height: int | None = None,
    render_game: bool | None = None,
    render_hud: bool | None = None,
    scale_rule: Any = None,
    args: list[Any] | None = None,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """
    Inspect or operate the live Uluru UI Editor inside MC_Editor.
    action: 'state', 'control_tree', 'refresh_json', 'refresh_hierarchy', 'refresh_property',
            'manual_update', 'save_screen', 'save_project', 'create_screen', 'switch_screen',
            'delete_screen', 'select_control', 'set_preview'.
    """
    act = action.lower()
    if act == "state":
        return _call_bridge("ui_get_state", {}, port=port, work_id=work_id)
    if act == "control_tree":
        return _call_bridge("ui_get_control_tree", {"max_depth": max_depth}, port=port, work_id=work_id)
    params: dict[str, Any] = {"action": act, "need_refresh": need_refresh}
    if screen_name:
        params["screen_name"] = screen_name
    if next_screen:
        params["next_screen"] = next_screen
    if control_path:
        params["control_path"] = control_path
    if project_path:
        params["project_path"] = project_path
    if width is not None:
        params["width"] = width
    if height is not None:
        params["height"] = height
    if render_game is not None:
        params["render_game"] = render_game
    if render_hud is not None:
        params["render_hud"] = render_hud
    if scale_rule is not None:
        params["scale_rule"] = scale_rule
    if args:
        params["args"] = args
    return _call_bridge("ui_action", params, port=port, work_id=work_id)


@mcp.tool()
def editor_preset_control(
    action: str = "list",
    addon_path: str = "",
    preset_id: str = "",
    object_id: str = "",
    attribute: str = "",
    value: Any = None,
    include_inner: bool = False,
    include_templates: bool = False,
    args: list[Any] | None = None,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """
    Inspect or operate the live Preset & Parts Editor inside MC_Editor.
    action: 'list', 'load', 'duplicate', 'remove', 'save_instances', 'set_attribute', 'undo', 'redo'.
    """
    act = action.lower()
    if act == "list":
        return _call_bridge(
            "preset_list",
            {"include_inner": include_inner, "include_templates": include_templates},
            port=port,
            work_id=work_id,
        )
    params: dict[str, Any] = {
        "action": act,
        "preset_id": preset_id,
        "object_id": object_id,
        "attribute": attribute,
        "value": value,
        "args": args or [],
    }
    if addon_path:
        params["addon_path"] = addon_path
    return _call_bridge("preset_action", params, port=port, work_id=work_id)


@mcp.tool()
def editor_spark_vfx(
    action: str = "refresh_materials",
    args: list[Any] | None = None,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """
    Operate Spark VFX/Model/PBR Material Editor inside MC_Editor.
    action:
    - 'reload', 'refresh_materials' (0 args)
    - 'refresh_texture' (2 args: [model_type, texture] e.g. ['model','tex']; OR 1 arg [rel_path_no_ext] -> reloadTexture)
    - 'reload_texture' (1 arg: [rel_path_no_ext]), 'refresh_geometry' ([name, need_rebuild?]),
      'refresh_animation' ([name, need_rebuild?]), 'refresh_particle' ([name])
    - 'refresh_model' ([type, model, animInfo]), 'refresh_bone' ([type, bone, box]), 'refresh_effect' ([effect, anim, group])
    - 'refresh_world_model' ([modelName: str, modelId: int], modelId MUST be integer e.g. -1 to spawn new, modelName='' deletes)
    - 'refresh_world_effect' ([effect_id, effect_type, effect_path, use_pos, pos, rot])
    - 'get_camera' (returns 2-elem DEGREES [pitch_deg, yaw_deg])
    - 'get_debug_camera' / 'set_debug_camera' (uses 3-elem RADIANS [rx_rad, ry_rad, rz_rad] for rot)
    - 'enable_debug_camera' ([bool]), 'get_local_player_pos', 'preview_weapon' ([itemDict]), 'drop_weapon'.
    """
    return _call_bridge("spark_action", {"action": action, "args": args or []}, port=port, work_id=work_id)


@mcp.tool()
def editor_call_rpc(
    plugin: str,
    method: str,
    args: list[Any] | None = None,
    kwargs: dict[str, Any] | None = None,
    await_result: bool = True,
    allow_unknown: bool = False,
    transport: str = "http",
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """Invoke any SunshineSDK client RPC method on a live plugin proxy (MC, Genesis, Uluru, Spark, Arena, Galaxy, Lightning, Rainbow, RNGL)."""
    return _call_bridge(
        "call_rpc",
        {
            "plugin": plugin,
            "method": method,
            "args": args or [],
            "kwargs": kwargs or {},
            "await_result": await_result,
            "allow_unknown": allow_unknown,
        },
        port=port,
        work_id=work_id,
        transport=transport,
    )


@mcp.tool()
def editor_inspect_api(
    target: str = "controller:MC",
    plugin: str = "",
    attr_path: str = "",
    filter: str = "",
    include_private: bool = False,
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """Read-only reflection on live MC_Editor objects: 'sunshine', 'module:<Name>', 'plugin:<Name>', 'controller:<Name>', or 'rpc:<Name>' (supports optional 'filter' substring & 'plugin' alias)."""
    return _call_bridge(
        "inspect_editor",
        {
            "target": target,
            "plugin": plugin,
            "attr_path": attr_path,
            "filter": filter,
            "include_private": include_private,
        },
        port=port,
        work_id=work_id,
    )


@mcp.tool()
def editor_batch_execute(
    operations: list[dict[str, Any]],
    stop_on_error: bool = True,
    undo_label: str = "MCP Batch",
    port: int | None = None,
    work_id: str | None = None,
) -> str:
    """Execute multiple live MC_Editor bridge actions in one atomic main-thread call with single SUndoStack undo grouping."""
    return _call_bridge(
        "batch_execute",
        {"operations": operations, "stop_on_error": stop_on_error, "undo_label": undo_label},
        port=port,
        work_id=work_id,
        timeout=60.0,
    )


@mcp.tool()
def editor_execute_python(code: str, port: int | None = None, work_id: str | None = None) -> str:
    """Execute Python 3.6 code inside MC_Editor's main thread. Disabled by default; requires MC_EDITOR_MCP_ALLOW_PYTHON=1."""
    return _call_bridge("execute_editor_python", {"code": code}, port=port, work_id=work_id)


# =============================================================================
# C. MCStudio Workspace, Pack Editing, Checkpoints, Validation, Packaging & Logs
# =============================================================================
@mcp.tool()
def studio_list_projects(kind: str = "all", limit: int = 50) -> str:
    """List local NetEase MCStudio works (AddOn and Map projects under E:\\MCStudioDownload\\work), sorted by last modified."""
    projects = list_studio_projects(kind=kind)
    return _to_json({"count": len(projects), "returned": min(len(projects), limit), "projects": projects[:limit]})


@mcp.tool()
def studio_get_project(project: str) -> str:
    """Get detailed structure, manifest versions, asset counts, and world pack bindings for an MCStudio project (path, work_id, or name)."""
    try:
        proj_dir = resolve_project(project)
        return _to_json({"ok": True, "project": get_project_details(proj_dir)})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_launch_editor(project: str, replace_existing: bool = False) -> str:
    """Launch local MC_Editor.exe for the specified MCStudio project (path, work_id, or name). Detects single-instance conflicts; set replace_existing=True to save & replace an open editor."""
    try:
        proj_dir = resolve_project(project)
        return _to_json(launch_editor_for_project(proj_dir, replace_existing=replace_existing))
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_list_pack_files(
    project: str,
    pack_kind: str = "all",
    subpath: str = "",
    pattern: str = "*",
    limit: int = 300,
) -> str:
    """List files inside a project's behavior and/or resource pack directories."""
    try:
        proj_dir = resolve_project(project)
        files = list_pack_files(proj_dir, pack_kind=pack_kind, subpath=subpath, pattern=pattern, limit=limit)
        return _to_json({"ok": True, "project_path": str(proj_dir), "count": len(files), "files": files})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_read_pack_file(project: str, rel_path: str, max_chars: int = 120000) -> str:
    """Read a text/JSON/Python/lang file inside an MCStudio project (binary-safe, path-traversal & junction guarded)."""
    try:
        proj_dir = resolve_project(project)
        return _to_json({"ok": True, **read_pack_file(proj_dir, rel_path, max_chars=max_chars)})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_write_pack_file(
    project: str,
    rel_path: str,
    content: str,
    validate_before_write: bool = True,
    reload_live_editor: bool = False,
) -> str:
    """
    Write a UTF-8 (no BOM) file inside an MCStudio project with NetEase ModSDK pre-checks.
    Optionally triggers live editor ReloadAddon targeted specifically at this project's work_id.
    """
    try:
        proj_dir = resolve_project(project)
        pre_issues: list[dict[str, Any]] = []
        if validate_before_write:
            low = rel_path.lower()
            if low.endswith(".py"):
                packs = find_pack_dirs(proj_dir)
                local_mods = _discover_local_modules(packs["behavior_packs"])
                pre_issues = validate_python_source(content, filename=rel_path, local_modules=local_mods)
                blocking = [i for i in pre_issues if i["severity"] == "error"]
                if blocking:
                    return _to_json(
                        {
                            "ok": False,
                            "blocked": True,
                            "error": "Blocked write due to NetEase Python 2.7 / ModSDK rule violations",
                            "issues": blocking,
                        }
                    )
            elif low.endswith(".json"):
                if ("particles/" in low.replace("\\", "/") or low.startswith("particles/")) and any(
                    ord(ch) > 127 for ch in content
                ):
                    return _to_json(
                        {
                            "ok": False,
                            "blocked": True,
                            "error": "Blocked write: particle JSON must be pure ASCII (no Chinese/non-ASCII characters).",
                        }
                    )
                json.loads(content)
            elif low.endswith(".lang"):
                for idx, ln in enumerate(content.splitlines(), start=1):
                    s = ln.strip()
                    if s and (s.startswith("#") or "=" not in s):
                        return _to_json(
                            {
                                "ok": False,
                                "blocked": True,
                                "error": f"Blocked write: invalid .lang line {idx} (no '#' comments; must be key=value).",
                            }
                        )

        res = write_pack_file(proj_dir, rel_path, content)
        res["warnings"] = [i for i in pre_issues if i["severity"] == "warning"]
        if reload_live_editor:
            try:
                res["live_reload"] = _bridge.call(
                    "reload_editor_resources", {"target": "addon"}, work_id=proj_dir.name
                )
            except Exception as exc:
                res["live_reload_skipped"] = str(exc)
        return _to_json(res)
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_create_ui_screen(
    project: str,
    screen_name: str,
    namespace: str = "",
    controls: dict[str, Any] | None = None,
    is_hud: bool = False,
    refresh_live_ui: bool = False,
) -> str:
    """Create a ModSDK JSON UI screen under resource_pack/ui/<screen_name>.json and safely register it in _ui_defs.json."""
    try:
        proj_dir = resolve_project(project)
        res = create_ui_screen_json(
            proj_dir,
            screen_name=screen_name,
            namespace=namespace or None,
            controls=controls,
            is_hud=is_hud,
        )
        if refresh_live_ui:
            try:
                res["live_ui_refresh"] = _bridge.call(
                    "ui_action",
                    {"action": "refresh_json", "screen_name": screen_name},
                    work_id=proj_dir.name,
                )
            except Exception as exc:
                res["live_ui_refresh_skipped"] = str(exc)
        return _to_json(res)
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_validate_project(project: str) -> str:
    """Run full NetEase ModSDK & submission rule audit on a project (Python 2.7, 456-module whitelist, JSON, ASCII particles, .lang, manifests, Molang, cross-dim & MP)."""
    try:
        proj_dir = resolve_project(project)
        return _to_json({"project_path": str(proj_dir), **validate_project(proj_dir)})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_bump_version(
    project: str,
    bump: str = "patch",
    explicit_version: list[int] | None = None,
    sync_live_level: bool = True,
) -> str:
    """
    Strictly increment manifest.json (header, modules, inter-pack dependencies) across behavior & resource packs
    and sync workspace world_*_packs.json. When sync_live_level=True and a live MC_Editor instance has this
    project open, also syncs the runtime level_path/world_*_packs.json so Save/ReloadMap cannot revert versions.
    """
    try:
        proj_dir = resolve_project(project)
        res = bump_pack_versions(proj_dir, bump=bump, explicit_version=explicit_version)
        synced_live: list[str] = []
        if sync_live_level:
            uuid_to_ver = res.get("uuid_to_version") or {}
            proj_resolved = str(proj_dir.resolve()).lower()
            try:
                live_instances = _bridge.list_instances(verify_health=True)
            except Exception:
                live_instances = []
            for inst in live_instances:
                if not inst.get("healthy"):
                    continue
                inst_wid = str(inst.get("work_id") or "")
                inst_pp = str(inst.get("project_path") or "")
                matched = (inst_wid == proj_dir.name) or (
                    inst_pp and str(Path(inst_pp).resolve()).lower() == proj_resolved
                )
                if not matched:
                    continue
                lvl = inst.get("level_path")
                if lvl:
                    lvl_dir = Path(str(lvl))
                    if lvl_dir.is_dir() and lvl_dir.resolve() != proj_dir.resolve():
                        synced_live.extend(sync_world_pack_versions_in_dir(lvl_dir, uuid_to_ver))
        res["synced_live_level_files"] = synced_live
        return _to_json(res)
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_package_upload_zip(
    project: str,
    output_dir: str = "",
    archive_prefix: str = "",
    require_validation_pass: bool = True,
    clean_old_zips: bool = False,
) -> str:
    """Package a clean NetEase submission _上传用_vX.Y.Z.zip (top-level packs, forward slashes, no junk, testzip verified)."""
    try:
        proj_dir = resolve_project(project)
        if require_validation_pass:
            audit = validate_project(proj_dir)
            if audit["blocked"]:
                return _to_json(
                    {
                        "ok": False,
                        "blocked": True,
                        "error": "Packaging blocked because project validation found errors. Fix them first or pass require_validation_pass=False.",
                        "validation": audit,
                    }
                )
        out = Path(output_dir) if output_dir else None
        return _to_json(
            package_upload_zip(
                proj_dir,
                output_dir=out,
                archive_prefix=archive_prefix or None,
                clean_old_zips=clean_old_zips,
            )
        )
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_checkpoint(
    action: str = "list",
    project: str = "",
    label: str = "",
    checkpoint_id: str = "",
    dry_run: bool = True,
    remove_added_files: bool = False,
    allow_cross_project: bool = False,
) -> str:
    """
    Manage persistent server-side project checkpoints & diffs (survive editor restarts, path-traversal guarded).
    action: 'create', 'list', 'diff', or 'restore'.
    """
    try:
        act = action.lower()
        proj_dir = resolve_project(project) if project else None
        if act == "create":
            if proj_dir is None:
                return _to_json({"ok": False, "error": "create requires project"})
            return _to_json(create_checkpoint(proj_dir, label=label))
        if act == "list":
            cps = list_checkpoints(project_dir=proj_dir)
            return _to_json({"ok": True, "count": len(cps), "checkpoints": cps})
        if act == "diff":
            if not checkpoint_id:
                return _to_json({"ok": False, "error": "diff requires checkpoint_id"})
            return _to_json({"ok": True, **diff_checkpoint(checkpoint_id, project_dir=proj_dir)})
        if act == "restore":
            if not checkpoint_id:
                return _to_json({"ok": False, "error": "restore requires checkpoint_id"})
            return _to_json(
                restore_checkpoint(
                    checkpoint_id,
                    project_dir=proj_dir,
                    remove_added_files=remove_added_files,
                    dry_run=dry_run,
                    allow_cross_project=allow_cross_project,
                )
            )
        return _to_json({"ok": False, "error": f"Unknown checkpoint action '{action}'"})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_read_logs(
    source: str = "sunshine",
    tail: int = 120,
    filter_text: str = "",
    level: str = "",
) -> str:
    """
    Read latest NetEase Editor / MCStudio / ModPC playtest logs (streaming tail reader).
    source: 'sunshine', 'sunshine_game', 'editor_engine', 'mcstudio', 'modpc_error', or 'edit_log'.
    """
    try:
        return _to_json(
            read_logs(
                source=source,
                tail=tail,
                filter_text=filter_text or None,
                level=level or None,
            )
        )
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


# =============================================================================
# D. GitHub-Inspired Engineering Tools (Patch, Cross-Ref Audit, Search, NBT, Playtest, Error Parser)
# =============================================================================
@mcp.tool()
def studio_patch_pack_file(
    project: str,
    rel_path: str,
    edits: list[dict[str, Any]],
    dry_run: bool = False,
    validate_before_write: bool = True,
    reload_live_editor: bool = False,
) -> str:
    """
    Surgically patch an existing pack file with one or more {target, replacement, replace_all?} edits
    (atomic all-or-nothing, inspired by unity-mcp apply_text_edits). Runs NetEase pre-write checks before saving.
    """
    try:
        proj_dir = resolve_project(project)
        preview = patch_pack_file(proj_dir, rel_path, edits=edits, dry_run=True)
        new_content = preview.pop("new_content", "")
        orig_sha = preview.get("original_sha256")

        pre_issues: list[dict[str, Any]] = []
        if validate_before_write:
            low = rel_path.lower()
            if low.endswith(".py"):
                packs = find_pack_dirs(proj_dir)
                local_mods = _discover_local_modules(packs["behavior_packs"])
                pre_issues = validate_python_source(new_content, filename=rel_path, local_modules=local_mods)
                blocking = [i for i in pre_issues if i["severity"] == "error"]
                if blocking:
                    return _to_json(
                        {
                            "ok": False,
                            "blocked": True,
                            "error": "Blocked patch due to NetEase Python 2.7 / ModSDK rule violations",
                            "issues": blocking,
                            "diff": preview["diff"],
                        }
                    )
            elif low.endswith(".json"):
                if ("particles/" in low.replace("\\", "/") or low.startswith("particles/")) and any(
                    ord(ch) > 127 for ch in new_content
                ):
                    return _to_json(
                        {
                            "ok": False,
                            "blocked": True,
                            "error": "Blocked patch: particle JSON must be pure ASCII.",
                        }
                    )
                json.loads(new_content)
            elif low.endswith(".lang"):
                for idx, ln in enumerate(new_content.splitlines(), start=1):
                    s = ln.strip()
                    if s and (s.startswith("#") or "=" not in s):
                        return _to_json(
                            {
                                "ok": False,
                                "blocked": True,
                                "error": f"Blocked patch: invalid .lang line {idx} (must be key=value, no '#' comments).",
                            }
                        )

        if dry_run:
            preview["warnings"] = [i for i in pre_issues if i["severity"] == "warning"]
            return _to_json(preview)

        res = patch_pack_file(proj_dir, rel_path, edits=edits, dry_run=False, expected_sha256=orig_sha)
        res.pop("new_content", None)
        res["warnings"] = [i for i in pre_issues if i["severity"] == "warning"]
        if reload_live_editor:
            try:
                res["live_reload"] = _bridge.call(
                    "reload_editor_resources", {"target": "addon"}, work_id=proj_dir.name
                )
            except Exception as exc:
                res["live_reload_skipped"] = str(exc)
        return _to_json(res)
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_analyze_project(project: str) -> str:
    """
    Cross-pack asset reference chain analyzer (inspired by mcdk-assistant):
    checks entity/attachable -> geometry/textures/animations/render_controllers, item/terrain atlases,
    UI _ui_defs & circular inheritance, and modMain.py RegisterSystem target classes.
    """
    try:
        proj_dir = resolve_project(project)
        return _to_json({"project_path": str(proj_dir), **analyze_project_references(proj_dir)})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_search_project(
    query: str,
    project: str = "",
    scope: str = "project",
    regex: bool = False,
    case_sensitive: bool = False,
    file_glob: str = "*",
    max_matches: int = 80,
) -> str:
    """
    Fuzzy/regex filename & content search across:
    - scope='project': a project's behavior/resource packs
    - scope='editor_res': official MCX64Editor/Res templates + Game/data/{resource_packs,behavior_packs}/vanilla
    - scope='vanilla': Game/data/{resource_packs,behavior_packs}/vanilla only (fast lookup for vanilla materials/entities)
    """
    try:
        proj_dir = resolve_project(project) if (scope == "project" and project) else None
        return _to_json(
            search_project_files(
                query=query,
                project_dir=proj_dir,
                scope=scope,
                regex=regex,
                case_sensitive=case_sensitive,
                file_glob=file_glob,
                max_matches=max_matches,
            )
        )
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_inspect_level_dat(project: str, include_all_tags: bool = False) -> str:
    """
    Parse a Bedrock Map project's level.dat (Little-Endian NBT) to inspect world name, SpawnX/Y/Z,
    GameType, Difficulty, RandomSeed, Generator, experiments, and gamerules without opening the map.
    """
    try:
        proj_dir = resolve_project(project)
        return _to_json(read_bedrock_level_dat(proj_dir / "level.dat", include_all_tags=include_all_tags))
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_playtest_config(
    action: str = "list_cppconfigs",
    project: str = "",
    settings: dict[str, Any] | None = None,
    add_coop_components: list[str] | None = None,
    remove_coop_components: list[str] | None = None,
    limit: int = 20,
) -> str:
    """
    Inspect ModPC .cppconfig playtest sessions or read/update a project's work.mcscfg test rules & cooperative addons
    (inspired by MCStudioHelper & mcpywrap). action: 'list_cppconfigs' or 'work_settings'.
    """
    try:
        act = action.lower()
        if act == "list_cppconfigs":
            return _to_json(list_playtest_configs(limit=limit))
        if act == "work_settings":
            if not project:
                return _to_json({"ok": False, "error": "work_settings requires project"})
            proj_dir = resolve_project(project)
            return _to_json(
                update_work_test_settings(
                    proj_dir,
                    settings=settings,
                    add_coop_components=add_coop_components,
                    remove_coop_components=remove_coop_components,
                )
            )
        return _to_json({"ok": False, "error": f"Unknown action '{action}'. Use 'list_cppconfigs' or 'work_settings'."})
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


@mcp.tool()
def studio_parse_errors(source: str = "modpc_error", max_items: int = 50) -> str:
    """
    Extract structured Python tracebacks (file, line, exception) and deduplicated JSON/Molang/engine errors
    from NetEase logs for fast self-healing debug loops (inspired by unity-mcp read_console & MCStudioHelper).
    source: 'modpc_error', 'sunshine', 'sunshine_game', 'editor_engine', 'mcstudio', or 'edit_log'.
    """
    try:
        return _to_json(parse_log_errors(source=source, max_items=max_items))
    except Exception as exc:
        return _to_json({"ok": False, "error": str(exc)})


# =============================================================================
# E. Read-Only MCP Resources (inspired by CoplayDev/unity-mcp)
# =============================================================================
@mcp.resource("mc-editor://status", description="Live MCStudio/MC_Editor process, plugin install, and bridge status.")
def resource_status() -> str:
    return editor_status(verify_health=False)


@mcp.resource("mc-editor://projects", description="Recent local NetEase MCStudio AddOn and Map projects.")
def resource_projects() -> str:
    return studio_list_projects(kind="all", limit=50)


@mcp.resource("mc-editor://logs/{source}", description="Structured error & traceback summary for a NetEase log source.")
def resource_log_errors(source: str) -> str:
    return studio_parse_errors(source=source, max_items=30)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
