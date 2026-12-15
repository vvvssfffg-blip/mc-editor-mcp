use std::collections::HashMap;
use std::path::{Path, PathBuf};

use serde_json::{json, Map, Value};

use crate::analyzer::{analyze_project_references, search_project_files};
use crate::bedrock_nbt::read_bedrock_level_dat;
use crate::bridge_client::{BridgeError, EditorBridgeClient};
use crate::checkpoints::{
    create_checkpoint, diff_checkpoint, list_checkpoints, restore_checkpoint,
};
use crate::logs_and_process::{
    check_plugin_installation, get_process_status, launch_editor_for_project, read_logs,
};
use crate::playtest::{list_playtest_configs, parse_log_errors, update_work_test_settings};
use crate::util::{err_json, to_json_pretty};
use crate::validator::{discover_local_modules, validate_project, validate_python_source};
use crate::workspace::{
    bump_pack_versions, canonical_clean, create_ui_screen_json, find_pack_dirs,
    get_project_details, list_pack_files, list_studio_projects, package_upload_zip,
    parse_version_triplet, patch_pack_file, read_pack_file, resolve_project,
    sync_world_pack_versions_in_dir, write_pack_file, PatchEdit,
};

fn tool_def(name: &str, description: &str, properties: Value, required: &[&str]) -> Value {
    let mut schema = Map::new();
    schema.insert("type".into(), Value::String("object".into()));
    schema.insert("properties".into(), properties);
    if !required.is_empty() {
        schema.insert(
            "required".into(),
            Value::Array(required.iter().map(|s| Value::String((*s).into())).collect()),
        );
    }
    json!({
        "name": name,
        "description": description,
        "inputSchema": Value::Object(schema),
    })
}

pub fn list_tools() -> Vec<Value> {
    vec![
        // A. Live Editor Control (19 tools)
        tool_def(
            "editor_status",
            "Get running MC_Editor/MCStudio processes, plugin install status, bridge instances, and live editor state.",
            json!({
                "port": {"type": "integer"},
                "work_id": {"type": "string"},
                "verify_health": {"type": "boolean", "default": true}
            }),
            &[],
        ),
        tool_def(
            "editor_capabilities",
            "List MC_MCP_Bridge capabilities and registered live editor action schemas (optionally filtered by category).",
            json!({
                "port": {"type": "integer"},
                "work_id": {"type": "string"},
                "category": {"type": "string", "default": ""}
            }),
            &[],
        ),
        tool_def(
            "editor_switch_sub_editor",
            "Switch active sub-editor inside MC_Editor: Map, Addon, Effect (Spark), UI (Uluru), Preset, Logic (Galaxy), or RNGL.",
            json!({
                "editor": {"type": "string"},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &["editor"],
        ),
        tool_def(
            "editor_list_windows",
            "List open Qt windows, tabbed views, and loaded Sunshine plugins in the live MC_Editor (defaults to visible_only=True to omit hidden menus/frames).",
            json!({
                "visible_only": {"type": "boolean", "default": true},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_save_project",
            "Save the open project/map in MC_Editor (set include_ui=True to also save Uluru UI project).",
            json!({
                "include_ui": {"type": "boolean", "default": false},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_reload_resources",
            "Hot-reload resources inside the live MC_Editor. target: 'addon', 'map', 'parts', or 'models'. Note: newly added behavior_pack/entities/*.json or new Python scripts require target='map' (save_project first).",
            json!({
                "target": {"type": "string", "default": "addon"},
                "addon_path": {"type": "string", "default": ""},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_undo_redo",
            "Inspect or trigger Undo/Redo in MC_Editor. action: 'state', 'undo', or 'redo'; scope: 'auto', 'qt', 'preset', 'genesis'.",
            json!({
                "action": {"type": "string", "default": "state"},
                "scope": {"type": "string", "default": "auto"},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_capture_screenshot",
            "Capture a PNG screenshot of the live MC_Editor 'viewport', 'main_window' (uses occlusion-free Qt grab), or engine 'take_picture(width, height)'. Optional focus_first brings MC_Editor to front before capture.",
            json!({
                "target": {"type": "string", "default": "viewport"},
                "output_path": {"type": "string", "default": ""},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "return_base64": {"type": "boolean", "default": false},
                "focus_first": {"type": "boolean", "default": false},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_focus_window",
            "Restore (if minimized) and bring the live MC_Editor main window to the foreground.",
            json!({
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_start_playtest",
            "Launch MC_Editor live Playtest / Debug C++ Game session (mode: 'debug_cpp', 'start_game', 'offline', or 'game_mode').",
            json!({
                "mode": {"type": "string", "default": "debug_cpp"},
                "enable": {"type": "boolean", "default": true},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_audit_models",
            "Audit all Bedrock .geo.json models and .entity.json links in the open project (or project_path) for coplanar Z-fighting flicker, duplicate silhouettes, Box-UV overlaps/OOB, non-integer sizes, ground clipping, and PNG size mismatches.",
            json!({
                "project_path": {"type": "string", "default": ""},
                "eps_plane": {"type": "number", "default": 0.035},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_hot_reload_entities",
            "Hot-reload modified entity geometries, textures, and addon definitions inside live MC_Editor.",
            json!({
                "textures": {"type": "array", "items": {"type": "string"}},
                "geometries": {"type": "array", "items": {"type": "string"}},
                "reload_addon": {"type": "boolean", "default": true},
                "reload_map": {"type": "boolean", "default": false},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_camera",
            "Move editor camera (x/y/z or entity_id), switch dimension, or set FOV/fly_speed/perspective.",
            json!({
                "x": {"type": "number"},
                "y": {"type": "number"},
                "z": {"type": "number"},
                "preview": {"type": "boolean", "default": false},
                "class_type": {"type": "string", "default": ""},
                "distance": {"type": "number"},
                "entity_id": {"type": "string", "default": ""},
                "fov": {"type": "number"},
                "fly_speed": {"type": "number"},
                "perspective": {"type": "integer"},
                "dimension": {"type": "integer"},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_run_command",
            "Run a Minecraft command inside the embedded MC_Editor game world (e.g. '/time set day', '/tp ...', '/fill ...').",
            json!({
                "command": {"type": "string"},
                "use_engine_cmd": {"type": "boolean", "default": false},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &["command"],
        ),
        tool_def(
            "editor_world_and_entities",
            "Query or manipulate entities, world info, game rules, and editor modes in the live editor. action: 'world_info', 'create_entity', 'batch_summon', 'delete_entities', 'select_entity', 'set_game_rule', 'set_mode'. Note: ai_enabled calls MC.ControlEntityAI(entity_id, enable) and ALWAYS requires entity_id.",
            json!({
                "action": {"type": "string", "default": "world_info"},
                "identifier": {"type": "string", "default": ""},
                "identifiers": {"type": "array", "items": {"type": "string"}},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "z": {"type": "number"},
                "columns": {"type": "integer", "default": 10},
                "spacing": {"type": "number", "default": 4.0},
                "fallback_summon": {"type": "boolean", "default": true},
                "entity_ids": {"type": "array", "items": {"type": "string"}},
                "entity_id": {"type": "string", "default": ""},
                "ai_enabled": {"type": "boolean"},
                "rule": {"type": "string", "default": ""},
                "value": {},
                "player_id": {"type": "string", "default": ""},
                "level_id": {"type": "string", "default": ""},
                "include_custom_blocks": {"type": "boolean", "default": false},
                "editor_mode": {"type": "string", "default": ""},
                "scene_mode": {"type": "boolean"},
                "game_mode": {"type": "boolean"},
                "preview_mode": {"type": "boolean"},
                "ui_visible": {"type": "boolean"},
                "weather_enable": {"type": "boolean"},
                "weather_change_enable": {"type": "boolean"},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_genesis_terrain",
            "Operate Genesis Map/Terrain Editor inside MC_Editor. action: 'select_area', 'set_tool', 'fill', 'replace', 'copy', 'paste', 'offset', 'pile', 'destroy', 'confirm', 'reset', 'cancel_select', 'stat_blocks', 'undo', 'redo'. fill args: [[{\"id\":\"minecraft:quartz_block\",\"auxid\":0,\"percent\":100,\"weight\":100}]] or shorthand [\"minecraft:quartz_block\"].",
            json!({
                "action": {"type": "string"},
                "pos1": {"type": "array", "items": {"type": "integer"}},
                "pos2": {"type": "array", "items": {"type": "integer"}},
                "operation_mode": {"type": "string", "default": ""},
                "material": {},
                "night_vision": {"type": "boolean"},
                "barrier": {"type": "boolean"},
                "bgm": {"type": "boolean"},
                "mask_enable": {"type": "boolean"},
                "mask_mode": {},
                "mask_materials": {},
                "args": {"type": "array", "items": {}},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &["action"],
        ),
        tool_def(
            "editor_ui_control",
            "Inspect or operate the live Uluru UI Editor inside MC_Editor. action: 'state', 'control_tree', 'refresh_json', 'refresh_hierarchy', 'refresh_property', 'manual_update', 'save_screen', 'save_project', 'create_screen', 'switch_screen', 'delete_screen', 'select_control', 'set_preview'.",
            json!({
                "action": {"type": "string", "default": "state"},
                "screen_name": {"type": "string", "default": ""},
                "next_screen": {"type": "string", "default": ""},
                "control_path": {"type": "string", "default": ""},
                "need_refresh": {"type": "boolean", "default": true},
                "project_path": {"type": "string", "default": ""},
                "max_depth": {"type": "integer", "default": 8},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "render_game": {"type": "boolean"},
                "render_hud": {"type": "boolean"},
                "scale_rule": {},
                "args": {"type": "array", "items": {}},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_preset_control",
            "Inspect or operate the Preset Editor inside MC_Editor. action: 'list', 'load', 'duplicate', 'remove', 'save_instances', 'set_attribute', 'undo', 'redo'.",
            json!({
                "action": {"type": "string", "default": "list"},
                "addon_path": {"type": "string", "default": ""},
                "preset_id": {"type": "string", "default": ""},
                "object_id": {"type": "string", "default": ""},
                "attribute": {"type": "string", "default": ""},
                "value": {},
                "include_inner": {"type": "boolean", "default": false},
                "include_templates": {"type": "boolean", "default": false},
                "args": {"type": "array", "items": {}},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_spark_vfx",
            "Operate Spark VFX/Model/PBR Material Editor inside MC_Editor. Supports reload, refresh_materials, refresh_texture([type,tex] or [rel_path]), reload_texture, refresh_geometry, refresh_animation, refresh_particle, refresh_model, refresh_bone, refresh_effect, refresh_world_model([modelName, int_modelId]), refresh_world_effect, get_camera (2-elem degrees), get_debug_camera/set_debug_camera (3-elem radians), enable_debug_camera, get_local_player_pos, preview_weapon, drop_weapon.",
            json!({
                "action": {"type": "string", "default": "refresh_materials"},
                "args": {"type": "array", "items": {}},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_call_rpc",
            "Invoke any SunshineSDK client RPC method on a live plugin proxy (MC, Genesis, Uluru, Spark, Arena, Galaxy, Lightning, Rainbow, RNGL).",
            json!({
                "plugin": {"type": "string"},
                "method": {"type": "string"},
                "args": {"type": "array", "items": {}},
                "kwargs": {"type": "object"},
                "await_result": {"type": "boolean", "default": true},
                "allow_unknown": {"type": "boolean", "default": false},
                "transport": {"type": "string", "default": "http"},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &["plugin", "method"],
        ),
        tool_def(
            "editor_inspect_api",
            "Read-only reflection on live MC_Editor objects: 'sunshine', 'module:<Name>', 'plugin:<Name>', 'controller:<Name>', or 'rpc:<Name>' (supports optional 'filter' substring & 'plugin' alias).",
            json!({
                "target": {"type": "string", "default": "controller:MC"},
                "plugin": {"type": "string", "default": ""},
                "attr_path": {"type": "string", "default": ""},
                "filter": {"type": "string", "default": ""},
                "include_private": {"type": "boolean", "default": false},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &[],
        ),
        tool_def(
            "editor_batch_execute",
            "Execute multiple live editor actions atomically in one call with automatic SUndoStack macro grouping (single Ctrl+Z).",
            json!({
                "operations": {"type": "array", "items": {"type": "object"}},
                "stop_on_error": {"type": "boolean", "default": true},
                "undo_label": {"type": "string", "default": "MCP Batch"},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &["operations"],
        ),
        tool_def(
            "editor_execute_python",
            "Execute Python 3.6 code inside MC_Editor's GUI main thread. DISABLED by default unless MC_EDITOR_MCP_ALLOW_PYTHON=1 is set before launching MC_Editor.",
            json!({
                "code": {"type": "string"},
                "port": {"type": "integer"},
                "work_id": {"type": "string"}
            }),
            &["code"],
        ),
        // B. Workspace, Validation, Checkpoints, Packaging & Logs (12 tools)
        tool_def(
            "studio_list_projects",
            "List local NetEase MCStudio AddOn and Map projects under MCSTUDIO_WORK_ROOT. kind: 'all', 'addon', or 'map'.",
            json!({
                "kind": {"type": "string", "default": "all"},
                "limit": {"type": "integer", "default": 50}
            }),
            &[],
        ),
        tool_def(
            "studio_get_project",
            "Inspect a local MCStudio project's packs, manifests, versions, asset counts, and world pack links. project: work_id, name, or directory path.",
            json!({
                "project": {"type": "string"}
            }),
            &["project"],
        ),
        tool_def(
            "studio_launch_editor",
            "Launch the local NetEase MC_Editor.exe pointing at the specified MCStudio project. Detects single-instance conflicts; set replace_existing=true to save and replace an already-open editor.",
            json!({
                "project": {"type": "string"},
                "replace_existing": {"type": "boolean", "default": false}
            }),
            &["project"],
        ),
        tool_def(
            "studio_list_pack_files",
            "List files inside a project's behavior_pack / resource_pack (filters cache/junk automatically). pack_kind: 'all', 'behavior', 'resource'.",
            json!({
                "project": {"type": "string"},
                "pack_kind": {"type": "string", "default": "all"},
                "subpath": {"type": "string", "default": ""},
                "pattern": {"type": "string", "default": "*"},
                "limit": {"type": "integer", "default": 300}
            }),
            &["project"],
        ),
        tool_def(
            "studio_read_pack_file",
            "Safely read a file inside a local MCStudio project (path-traversal & binary guarded).",
            json!({
                "project": {"type": "string"},
                "rel_path": {"type": "string"},
                "max_chars": {"type": "integer", "default": 120000}
            }),
            &["project", "rel_path"],
        ),
        tool_def(
            "studio_write_pack_file",
            "Safely write a file inside a local MCStudio project with Junction protection and pre-write NetEase rule checks (Python 2.7, 456-module whitelist, JSON, pure-ASCII particles, .lang).",
            json!({
                "project": {"type": "string"},
                "rel_path": {"type": "string"},
                "content": {"type": "string"},
                "validate_before_write": {"type": "boolean", "default": true},
                "reload_live_editor": {"type": "boolean", "default": false}
            }),
            &["project", "rel_path", "content"],
        ),
        tool_def(
            "studio_create_ui_screen",
            "Create a ModSDK JSON UI screen under resource_pack/ui/<screen_name>.json and safely register it in _ui_defs.json.",
            json!({
                "project": {"type": "string"},
                "screen_name": {"type": "string"},
                "namespace": {"type": "string", "default": ""},
                "controls": {"type": "object"},
                "is_hud": {"type": "boolean", "default": false},
                "refresh_live_ui": {"type": "boolean", "default": false}
            }),
            &["project", "screen_name"],
        ),
        tool_def(
            "studio_validate_project",
            "Run full NetEase ModSDK & submission rule audit on a project (Python 2.7, 456-module whitelist, JSON, ASCII particles, .lang, manifests, Molang, cross-dim & MP).",
            json!({
                "project": {"type": "string"}
            }),
            &["project"],
        ),
        tool_def(
            "studio_bump_version",
            "Strictly increment manifest.json (header, modules, inter-pack dependencies) across behavior & resource packs and sync workspace & live editor runtime world_*_packs.json.",
            json!({
                "project": {"type": "string"},
                "bump": {"type": "string", "default": "patch"},
                "explicit_version": {"type": "array", "items": {"type": "integer"}},
                "sync_live_level": {"type": "boolean", "default": true}
            }),
            &["project"],
        ),
        tool_def(
            "studio_package_upload_zip",
            "Package a clean NetEase submission _上传用_vX.Y.Z.zip (top-level packs, forward slashes, no junk, CRC verified).",
            json!({
                "project": {"type": "string"},
                "output_dir": {"type": "string", "default": ""},
                "archive_prefix": {"type": "string", "default": ""},
                "require_validation_pass": {"type": "boolean", "default": true},
                "clean_old_zips": {"type": "boolean", "default": false}
            }),
            &["project"],
        ),
        tool_def(
            "studio_checkpoint",
            "Manage persistent server-side project checkpoints & diffs (survive editor restarts, path-traversal guarded). action: 'create', 'list', 'diff', or 'restore'.",
            json!({
                "action": {"type": "string", "default": "list"},
                "project": {"type": "string", "default": ""},
                "label": {"type": "string", "default": ""},
                "checkpoint_id": {"type": "string", "default": ""},
                "dry_run": {"type": "boolean", "default": true},
                "remove_added_files": {"type": "boolean", "default": false},
                "allow_cross_project": {"type": "boolean", "default": false}
            }),
            &[],
        ),
        tool_def(
            "studio_read_logs",
            "Read latest NetEase Editor / MCStudio / ModPC playtest logs (streaming tail reader with UTF-8/GB18030 decoding). source: 'sunshine', 'sunshine_game', 'editor_engine', 'mcstudio', 'modpc_error', or 'edit_log'.",
            json!({
                "source": {"type": "string", "default": "sunshine"},
                "tail": {"type": "integer", "default": 120},
                "filter_text": {"type": "string", "default": ""},
                "level": {"type": "string", "default": ""}
            }),
            &[],
        ),
        // C. Advanced Engineering Tools (6 tools)
        tool_def(
            "studio_patch_pack_file",
            "Surgically patch an existing pack file with one or more {target, replacement, replace_all?} edits (atomic, CRLF-preserving, non-overlapping, TOCTOU-guarded) with NetEase pre-write checks.",
            json!({
                "project": {"type": "string"},
                "rel_path": {"type": "string"},
                "edits": {"type": "array", "items": {"type": "object"}},
                "dry_run": {"type": "boolean", "default": false},
                "validate_before_write": {"type": "boolean", "default": true},
                "reload_live_editor": {"type": "boolean", "default": false}
            }),
            &["project", "rel_path", "edits"],
        ),
        tool_def(
            "studio_analyze_project",
            "Cross-pack asset reference chain analyzer: checks entity/attachable -> geometry/textures/animations/render_controllers, item/terrain atlases, UI _ui_defs & circular inheritance, and RegisterSystem target classes.",
            json!({
                "project": {"type": "string"}
            }),
            &["project"],
        ),
        tool_def(
            "studio_search_project",
            "Fast filename & content search across a project's packs (scope='project'), official MCX64Editor/Res + vanilla packs (scope='editor_res'), or vanilla packs only (scope='vanilla').",
            json!({
                "query": {"type": "string"},
                "project": {"type": "string", "default": ""},
                "scope": {"type": "string", "default": "project"},
                "regex": {"type": "boolean", "default": false},
                "case_sensitive": {"type": "boolean", "default": false},
                "file_glob": {"type": "string", "default": "*"},
                "max_matches": {"type": "integer", "default": 80}
            }),
            &["query"],
        ),
        tool_def(
            "studio_inspect_level_dat",
            "Parse a Bedrock Map project's level.dat (Little-Endian NBT) to inspect world name, SpawnX/Y/Z, GameType, Difficulty, RandomSeed, Generator, experiments, and gamerules.",
            json!({
                "project": {"type": "string"},
                "include_all_tags": {"type": "boolean", "default": false}
            }),
            &["project"],
        ),
        tool_def(
            "studio_playtest_config",
            "Inspect ModPC .cppconfig playtest sessions or read/update a project's work.mcscfg test rules & cooperative addons. action: 'list_cppconfigs' or 'work_settings'.",
            json!({
                "action": {"type": "string", "default": "list_cppconfigs"},
                "project": {"type": "string", "default": ""},
                "settings": {"type": "object"},
                "add_coop_components": {"type": "array", "items": {"type": "string"}},
                "remove_coop_components": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 20}
            }),
            &[],
        ),
        tool_def(
            "studio_parse_errors",
            "Extract structured Python tracebacks (file, line, exception) and deduplicated JSON/Molang/engine errors from NetEase logs. source: 'modpc_error', 'sunshine', 'sunshine_game', 'editor_engine', 'mcstudio', or 'edit_log'.",
            json!({
                "source": {"type": "string", "default": "modpc_error"},
                "max_items": {"type": "integer", "default": 50}
            }),
            &[],
        ),
    ]
}

pub fn list_resources() -> Vec<Value> {
    vec![
        json!({
            "uri": "mc-editor://status",
            "name": "status",
            "description": "Live MCStudio/MC_Editor process, plugin install, and bridge status.",
            "mimeType": "application/json",
        }),
        json!({
            "uri": "mc-editor://projects",
            "name": "projects",
            "description": "Recent local NetEase MCStudio AddOn and Map projects.",
            "mimeType": "application/json",
        }),
    ]
}

pub fn list_resource_templates() -> Vec<Value> {
    vec![json!({
        "uriTemplate": "mc-editor://logs/{source}",
        "name": "log_errors",
        "description": "Structured error & traceback summary for a NetEase log source.",
        "mimeType": "application/json",
    })]
}

pub fn read_resource(bridge: &EditorBridgeClient, uri: &str) -> Result<Value, String> {
    let text = if uri == "mc-editor://status" {
        dispatch_tool(bridge, "editor_status", &json!({"verify_health": false}))
    } else if uri == "mc-editor://projects" {
        dispatch_tool(
            bridge,
            "studio_list_projects",
            &json!({"kind": "all", "limit": 50}),
        )
    } else if let Some(source) = uri.strip_prefix("mc-editor://logs/") {
        if source.is_empty() {
            return Err("Log source must not be empty".into());
        }
        dispatch_tool(
            bridge,
            "studio_parse_errors",
            &json!({"source": source, "max_items": 30}),
        )
    } else {
        return Err(format!("Unknown resource URI: {uri}"));
    };

    Ok(json!({
        "contents": [{
            "uri": uri,
            "mimeType": "application/json",
            "text": text,
        }]
    }))
}

fn arg_str<'a>(args: &'a Value, key: &str) -> Option<&'a str> {
    args.get(key).and_then(|v| v.as_str())
}

fn arg_bool(args: &Value, key: &str, default: bool) -> bool {
    args.get(key).and_then(|v| v.as_bool()).unwrap_or(default)
}

fn arg_opt_bool(args: &Value, key: &str) -> Option<bool> {
    args.get(key).and_then(|v| v.as_bool())
}

fn arg_opt_u16(args: &Value, key: &str) -> Option<u16> {
    args.get(key)
        .and_then(|v| v.as_u64())
        .and_then(|n| u16::try_from(n).ok())
}

fn arg_opt_i64(args: &Value, key: &str) -> Option<i64> {
    args.get(key).and_then(|v| v.as_i64())
}

fn arg_opt_f64(args: &Value, key: &str) -> Option<f64> {
    args.get(key).and_then(|v| v.as_f64())
}

fn arg_usize(args: &Value, key: &str, default: usize) -> usize {
    args.get(key)
        .and_then(|v| v.as_u64())
        .map(|n| n as usize)
        .unwrap_or(default)
}

fn arg_work_id<'a>(args: &'a Value) -> Option<&'a str> {
    arg_str(args, "work_id").filter(|s| !s.is_empty())
}

fn call_bridge_json(
    bridge: &EditorBridgeClient,
    method: &str,
    params: Value,
    port: Option<u16>,
    work_id: Option<&str>,
    timeout_secs: f64,
    transport: &str,
) -> Value {
    match bridge.call(method, params, port, work_id, timeout_secs, transport) {
        Ok(res) => json!({"ok": true, "action": method, "result": res}),
        Err(BridgeError::NotConnected(msg)) => json!({
            "ok": false,
            "connected": false,
            "error": msg,
            "plugin_install": check_plugin_installation(None),
            "processes": get_process_status(),
        }),
        Err(BridgeError::Rpc {
            message,
            code,
            data,
        }) => json!({
            "ok": false,
            "connected": true,
            "action": method,
            "error_code": code,
            "error": message,
            "data": data.unwrap_or(Value::Null),
        }),
    }
}

fn prewrite_validate(
    proj_dir: &Path,
    rel_path: &str,
    content: &str,
    diff_on_block: Option<&str>,
) -> Result<Vec<Value>, Value> {
    let low = rel_path.to_lowercase();
    if low.ends_with(".py") {
        let packs = find_pack_dirs(proj_dir);
        let local_mods = discover_local_modules(&packs.behavior_packs);
        let pre_issues = validate_python_source(content, rel_path, None, Some(&local_mods));
        let blocking: Vec<Value> = pre_issues
            .iter()
            .filter(|i| i.get("severity").and_then(|v| v.as_str()) == Some("error"))
            .cloned()
            .collect();
        if !blocking.is_empty() {
            let mut m = Map::new();
            m.insert("ok".into(), Value::Bool(false));
            m.insert("blocked".into(), Value::Bool(true));
            m.insert(
                "error".into(),
                Value::String(
                    "Blocked write due to NetEase Python 2.7 / ModSDK rule violations".into(),
                ),
            );
            m.insert("issues".into(), Value::Array(blocking));
            if let Some(d) = diff_on_block {
                m.insert("diff".into(), Value::String(d.to_string()));
            }
            return Err(Value::Object(m));
        }
        let warnings: Vec<Value> = pre_issues
            .into_iter()
            .filter(|i| i.get("severity").and_then(|v| v.as_str()) == Some("warning"))
            .collect();
        return Ok(warnings);
    }
    if low.ends_with(".json") {
        let norm = low.replace('\\', "/");
        if (norm.contains("particles/") || norm.starts_with("particles/")) && !content.is_ascii() {
            return Err(json!({
                "ok": false,
                "blocked": true,
                "error": "Blocked write: particle JSON must be pure ASCII.",
            }));
        }
        if let Err(e) = serde_json::from_str::<Value>(content) {
            return Err(json!({
                "ok": false,
                "blocked": true,
                "error": format!("Blocked write: invalid JSON ({e})."),
            }));
        }
    } else if low.ends_with(".lang") {
        for (idx, ln) in content.lines().enumerate() {
            let s = ln.trim();
            if !s.is_empty() && (s.starts_with('#') || !s.contains('=')) {
                return Err(json!({
                    "ok": false,
                    "blocked": true,
                    "error": format!(
                        "Blocked write: invalid .lang line {} (no '#' comments; must be key=value).",
                        idx + 1
                    ),
                }));
            }
        }
    }
    Ok(Vec::new())
}

pub fn dispatch_tool(bridge: &EditorBridgeClient, name: &str, args: &Value) -> String {
    let val = dispatch_tool_val(bridge, name, args);
    to_json_pretty(&val)
}

pub fn dispatch_tool_val(bridge: &EditorBridgeClient, name: &str, args: &Value) -> Value {
    let port = arg_opt_u16(args, "port");
    let wid = arg_work_id(args);

    match name {
        "editor_status" => {
            let verify_health = arg_bool(args, "verify_health", true);
            let instances = bridge.list_instances(verify_health);
            let mut payload = Map::new();
            payload.insert("plugin_install".into(), check_plugin_installation(None));
            payload.insert("processes".into(), get_process_status());
            payload.insert("bridge_instances".into(), Value::Array(instances.clone()));
            payload.insert("live_status".into(), Value::Null);

            let mut should_query_live = port.is_some();
            if !should_query_live && !instances.is_empty() {
                if verify_health {
                    let has_healthy = instances.iter().any(|i| {
                        let wid_ok = wid
                            .map(|w| i.get("work_id").and_then(|v| v.as_str()) == Some(w))
                            .unwrap_or(true);
                        wid_ok && i.get("healthy").and_then(|v| v.as_bool()) == Some(true)
                    });
                    should_query_live = has_healthy;
                    if !has_healthy {
                        let suffix = wid
                            .map(|w| format!(" for work_id='{w}'"))
                            .unwrap_or_default();
                        payload.insert(
                            "live_status_error".into(),
                            Value::String(format!(
                                "No healthy MC_Editor bridge instance found{suffix} (registered instance(s) failed health probe)."
                            )),
                        );
                    }
                } else {
                    should_query_live = true;
                }
            }

            if should_query_live {
                match bridge.call("get_editor_status", json!({}), port, wid, 10.0, "http") {
                    Ok(st) => {
                        payload.insert("live_status".into(), st);
                    }
                    Err(e) => {
                        payload.insert("live_status_error".into(), Value::String(e.to_string()));
                    }
                }
            }
            Value::Object(payload)
        }

        "editor_capabilities" => {
            let cat = arg_str(args, "category").unwrap_or("");
            let caps = match bridge.call("get_bridge_capabilities", json!({}), port, wid, 30.0, "http") {
                Ok(v) => v,
                Err(e) => return err_json(e.to_string()),
            };
            let act_p = if cat.is_empty() {
                json!({})
            } else {
                json!({"category": cat})
            };
            let actions = match bridge.call("list_actions", act_p, port, wid, 30.0, "http") {
                Ok(v) => v,
                Err(e) => return err_json(e.to_string()),
            };
            json!({"ok": true, "capabilities": caps, "actions": actions})
        }

        "editor_switch_sub_editor" => {
            let Some(ed) = arg_str(args, "editor") else {
                return err_json("editor is required");
            };
            call_bridge_json(bridge, "switch_sub_editor", json!({"editor": ed}), port, wid, 30.0, "http")
        }

        "editor_list_windows" => {
            let visible_only = arg_bool(args, "visible_only", true);
            let wins = match bridge.call(
                "list_windows",
                json!({"visible_only": visible_only}),
                port,
                wid,
                30.0,
                "http",
            ) {
                Ok(v) => v,
                Err(e) => return err_json(e.to_string()),
            };
            let plugs = match bridge.call("list_plugins", json!({}), port, wid, 30.0, "http") {
                Ok(v) => v,
                Err(e) => return err_json(e.to_string()),
            };
            json!({"ok": true, "windows": wins, "plugins": plugs})
        }

        "editor_save_project" => {
            let include_ui = arg_bool(args, "include_ui", false);
            call_bridge_json(
                bridge,
                "save_project",
                json!({"include_ui": include_ui}),
                port,
                wid,
                30.0,
                "http",
            )
        }

        "editor_reload_resources" => {
            let target = arg_str(args, "target").unwrap_or("addon");
            let mut p = Map::new();
            p.insert("target".into(), Value::String(target.into()));
            if let Some(ap) = arg_str(args, "addon_path").filter(|s| !s.is_empty()) {
                p.insert("addon_path".into(), Value::String(ap.into()));
            }
            call_bridge_json(bridge, "reload_editor_resources", Value::Object(p), port, wid, 30.0, "http")
        }

        "editor_undo_redo" => {
            let act = arg_str(args, "action").unwrap_or("state").to_lowercase();
            let scope = arg_str(args, "scope").unwrap_or("auto");
            match act.as_str() {
                "state" => call_bridge_json(bridge, "get_undo_state", json!({}), port, wid, 30.0, "http"),
                "undo" | "redo" => call_bridge_json(bridge, &act, json!({"scope": scope}), port, wid, 30.0, "http"),
                _ => err_json(format!("Invalid action '{act}'. Use 'state', 'undo', or 'redo'.")),
            }
        }

        "editor_capture_screenshot" => {
            let target = arg_str(args, "target").unwrap_or("viewport");
            let return_b64 = arg_bool(args, "return_base64", false);
            let focus_first = arg_bool(args, "focus_first", false);
            let mut p = Map::new();
            p.insert("target".into(), Value::String(target.into()));
            p.insert("return_base64".into(), Value::Bool(return_b64));
            p.insert("focus_first".into(), Value::Bool(focus_first));
            if let Some(op) = arg_str(args, "output_path").filter(|s| !s.is_empty()) {
                p.insert("output_path".into(), Value::String(op.into()));
            }
            if let Some(w) = arg_opt_i64(args, "width") {
                p.insert("width".into(), Value::from(w));
            }
            if let Some(h) = arg_opt_i64(args, "height") {
                p.insert("height".into(), Value::from(h));
            }
            call_bridge_json(bridge, "capture_screenshot", Value::Object(p), port, wid, 30.0, "http")
        }

        "editor_focus_window" => {
            call_bridge_json(bridge, "focus_editor_window", json!({}), port, wid, 15.0, "http")
        }

        "editor_start_playtest" => {
            let mode = arg_str(args, "mode").unwrap_or("debug_cpp");
            let enable = arg_bool(args, "enable", true);
            call_bridge_json(
                bridge,
                "start_playtest",
                json!({"mode": mode, "enable": enable}),
                port,
                wid,
                30.0,
                "http",
            )
        }

        "editor_audit_models" => {
            let mut p = Map::new();
            if let Some(pp) = arg_str(args, "project_path").filter(|s| !s.is_empty()) {
                p.insert("project_path".into(), Value::String(pp.into()));
            }
            if let Some(eps) = arg_opt_f64(args, "eps_plane") {
                p.insert("eps_plane".into(), json!(eps));
            }
            call_bridge_json(bridge, "audit_models", Value::Object(p), port, wid, 60.0, "http")
        }

        "editor_hot_reload_entities" => {
            let mut p = Map::new();
            if let Some(arr) = args.get("textures").filter(|v| v.is_array()) {
                p.insert("textures".into(), arr.clone());
            }
            if let Some(arr) = args.get("geometries").filter(|v| v.is_array()) {
                p.insert("geometries".into(), arr.clone());
            }
            p.insert("reload_addon".into(), Value::Bool(arg_bool(args, "reload_addon", true)));
            p.insert("reload_map".into(), Value::Bool(arg_bool(args, "reload_map", false)));
            call_bridge_json(bridge, "hot_reload_entities", Value::Object(p), port, wid, 60.0, "http")
        }

        "editor_camera" => {
            let x = arg_opt_f64(args, "x");
            let y = arg_opt_f64(args, "y");
            let z = arg_opt_f64(args, "z");
            let any_coord = x.is_some() || y.is_some() || z.is_some();
            let all_coord = x.is_some() && y.is_some() && z.is_some();
            if any_coord && !all_coord {
                return err_json("x, y, and z must all be provided together when moving camera by coordinates.");
            }
            let preview = arg_bool(args, "preview", false);
            let class_type = arg_str(args, "class_type").unwrap_or("");
            let distance = arg_opt_f64(args, "distance");
            let entity_id = arg_str(args, "entity_id").unwrap_or("");
            let dimension = arg_opt_i64(args, "dimension");

            let mut ops: Vec<Value> = Vec::new();
            if let (Some(dim), true, false) = (dimension, all_coord, preview) {
                let mut dp = Map::new();
                dp.insert("dimension".into(), Value::from(dim));
                dp.insert("pos".into(), json!([x.unwrap(), y.unwrap(), z.unwrap()]));
                if let Some(d) = distance {
                    dp.insert("distance".into(), json!(d));
                }
                ops.push(json!({"action": "change_dimension", "params": Value::Object(dp)}));
            } else {
                if let Some(dim) = dimension {
                    ops.push(json!({"action": "change_dimension", "params": {"dimension": dim}}));
                }
                if all_coord {
                    let mut fp = Map::new();
                    fp.insert("x".into(), json!(x.unwrap()));
                    fp.insert("y".into(), json!(y.unwrap()));
                    fp.insert("z".into(), json!(z.unwrap()));
                    fp.insert("preview".into(), Value::Bool(preview));
                    if !class_type.is_empty() {
                        fp.insert("class_type".into(), Value::String(class_type.into()));
                    }
                    if let Some(d) = distance {
                        fp.insert("distance".into(), json!(d));
                    }
                    ops.push(json!({"action": "fly_to_position", "params": Value::Object(fp)}));
                } else if !entity_id.is_empty() {
                    ops.push(json!({"action": "fly_to_entity", "params": {"entity_id": entity_id}}));
                }
            }

            let mut cam = Map::new();
            if let Some(v) = arg_opt_f64(args, "fov") {
                cam.insert("fov".into(), json!(v));
            }
            if let Some(v) = arg_opt_f64(args, "fly_speed") {
                cam.insert("fly_speed".into(), json!(v));
            }
            if let Some(v) = arg_opt_i64(args, "perspective") {
                cam.insert("perspective".into(), json!(v));
            }
            if !cam.is_empty() {
                ops.push(json!({"action": "set_camera", "params": Value::Object(cam)}));
            }

            if ops.is_empty() {
                call_bridge_json(bridge, "get_world_info", json!({}), port, wid, 30.0, "http")
            } else if ops.len() == 1 {
                let act = ops[0].get("action").and_then(|v| v.as_str()).unwrap_or("");
                let p = ops[0].get("params").cloned().unwrap_or(json!({}));
                call_bridge_json(bridge, act, p, port, wid, 30.0, "http")
            } else {
                call_bridge_json(
                    bridge,
                    "batch_execute",
                    json!({"operations": ops, "undo_label": "MCP Camera"}),
                    port,
                    wid,
                    30.0,
                    "http",
                )
            }
        }

        "editor_run_command" => {
            let Some(cmd) = arg_str(args, "command") else {
                return err_json("command is required");
            };
            let use_eng = arg_bool(args, "use_engine_cmd", false);
            call_bridge_json(
                bridge,
                "run_editor_command",
                json!({"command": cmd, "use_engine_cmd": use_eng}),
                port,
                wid,
                30.0,
                "http",
            )
        }

        "editor_world_and_entities" => {
            let act = arg_str(args, "action").unwrap_or("world_info").to_lowercase();
            match act.as_str() {
                "world_info" => {
                    let mut p = Map::new();
                    p.insert(
                        "include_custom_blocks".into(),
                        Value::Bool(arg_bool(args, "include_custom_blocks", false)),
                    );
                    if let Some(lid) = arg_str(args, "level_id").filter(|s| !s.is_empty()) {
                        p.insert("level_id".into(), Value::String(lid.into()));
                    }
                    call_bridge_json(bridge, "get_world_info", Value::Object(p), port, wid, 30.0, "http")
                }
                "create_entity" => {
                    let ident = arg_str(args, "identifier").unwrap_or("");
                    let (x, y, z) = (arg_opt_f64(args, "x"), arg_opt_f64(args, "y"), arg_opt_f64(args, "z"));
                    if ident.is_empty() || x.is_none() || y.is_none() || z.is_none() {
                        return err_json("create_entity requires identifier, x, y, z");
                    }
                    let fallback = arg_bool(args, "fallback_summon", true);
                    call_bridge_json(
                        bridge,
                        "create_entity",
                        json!({"identifier": ident, "x": x.unwrap(), "y": y.unwrap(), "z": z.unwrap(), "fallback_summon": fallback}),
                        port,
                        wid,
                        30.0,
                        "http",
                    )
                }
                "batch_summon" => {
                    let Some(idents) = args.get("identifiers").filter(|v| v.is_array()) else {
                        return err_json("batch_summon requires identifiers array");
                    };
                    let (x, y, z) = (arg_opt_f64(args, "x"), arg_opt_f64(args, "y"), arg_opt_f64(args, "z"));
                    if x.is_none() || y.is_none() || z.is_none() {
                        return err_json("batch_summon requires x, y, z");
                    }
                    call_bridge_json(
                        bridge,
                        "batch_summon_entities",
                        json!({
                            "identifiers": idents,
                            "x": x.unwrap(),
                            "y": y.unwrap(),
                            "z": z.unwrap(),
                            "columns": arg_opt_i64(args, "columns").unwrap_or(10),
                            "spacing": arg_opt_f64(args, "spacing").unwrap_or(4.0),
                        }),
                        port,
                        wid,
                        60.0,
                        "http",
                    )
                }
                "delete_entities" => {
                    let p = if let Some(arr) = args.get("entity_ids").filter(|v| v.is_array()) {
                        json!({"entity_ids": arr})
                    } else {
                        json!({})
                    };
                    call_bridge_json(bridge, "delete_entities", p, port, wid, 30.0, "http")
                }
                "select_entity" => {
                    let mut p = Map::new();
                    if let Some(eid) = arg_str(args, "entity_id").filter(|s| !s.is_empty()) {
                        p.insert("entity_id".into(), Value::String(eid.into()));
                    }
                    if let Some(ai) = arg_opt_bool(args, "ai_enabled") {
                        p.insert("ai_enabled".into(), Value::Bool(ai));
                    }
                    call_bridge_json(bridge, "select_entity", Value::Object(p), port, wid, 30.0, "http")
                }
                "set_game_rule" => {
                    let rule = arg_str(args, "rule").unwrap_or("");
                    if rule.is_empty() {
                        return err_json("set_game_rule requires rule");
                    }
                    let mut p = Map::new();
                    p.insert("rule".into(), Value::String(rule.into()));
                    p.insert("value".into(), args.get("value").cloned().unwrap_or(Value::Null));
                    if let Some(pid) = arg_str(args, "player_id").filter(|s| !s.is_empty()) {
                        p.insert("player_id".into(), Value::String(pid.into()));
                    }
                    call_bridge_json(bridge, "set_game_rule", Value::Object(p), port, wid, 30.0, "http")
                }
                "set_mode" => {
                    let mut mp = Map::new();
                    if let Some(em) = arg_str(args, "editor_mode").filter(|s| !s.is_empty()) {
                        mp.insert("editor_mode".into(), Value::String(em.into()));
                    }
                    for k in [
                        "scene_mode",
                        "game_mode",
                        "preview_mode",
                        "ui_visible",
                        "weather_enable",
                        "weather_change_enable",
                    ] {
                        if let Some(b) = arg_opt_bool(args, k) {
                            mp.insert(k.into(), Value::Bool(b));
                        }
                    }
                    if let Some(ai) = arg_opt_bool(args, "ai_enabled") {
                        let eid = arg_str(args, "entity_id").unwrap_or("");
                        if eid.is_empty() {
                            return err_json(
                                "ai_enabled calls MC.ControlEntityAI(entity_id, enable) and requires entity_id. Provide entity_id (with action='select_entity' or action='set_mode').",
                            );
                        }
                        if mp.is_empty() {
                            return call_bridge_json(
                                bridge,
                                "select_entity",
                                json!({"entity_id": eid, "ai_enabled": ai}),
                                port,
                                wid,
                                30.0,
                                "http",
                            );
                        }
                        return call_bridge_json(
                            bridge,
                            "batch_execute",
                            json!({
                                "operations": [
                                    {"action": "set_editor_mode", "params": Value::Object(mp)},
                                    {"action": "select_entity", "params": {"entity_id": eid, "ai_enabled": ai}},
                                ],
                                "undo_label": "MCP Mode & Entity AI",
                            }),
                            port,
                            wid,
                            30.0,
                            "http",
                        );
                    }
                    if mp.is_empty() {
                        return err_json(
                            "set_mode requires at least one mode parameter (editor_mode, scene_mode, game_mode, preview_mode, ui_visible, weather_enable, weather_change_enable).",
                        );
                    }
                    call_bridge_json(bridge, "set_editor_mode", Value::Object(mp), port, wid, 30.0, "http")
                }
                _ => err_json(format!("Unknown action '{act}'")),
            }
        }

        "editor_genesis_terrain" => {
            let Some(act_raw) = arg_str(args, "action") else {
                return err_json("action is required");
            };
            let act = act_raw.to_lowercase();
            if act == "select_area" {
                let mut p = Map::new();
                let p1 = args.get("pos1").filter(|v| !v.is_null());
                let p2 = args.get("pos2").filter(|v| !v.is_null());
                if p1.is_some() || p2.is_some() {
                    let ok1 = p1.and_then(|v| v.as_array()).map(|a| a.len() == 3).unwrap_or(false);
                    let ok2 = p2.and_then(|v| v.as_array()).map(|a| a.len() == 3).unwrap_or(false);
                    if !ok1 || !ok2 {
                        return err_json("When providing bounds, select_area requires pos1=[x,y,z] and pos2=[x,y,z]");
                    }
                    p.insert("pos1".into(), p1.unwrap().clone());
                    p.insert("pos2".into(), p2.unwrap().clone());
                }
                return call_bridge_json(bridge, "genesis_select_area", Value::Object(p), port, wid, 30.0, "http");
            }
            if act == "set_tool" {
                let mut p = Map::new();
                if let Some(om) = arg_str(args, "operation_mode").filter(|s| !s.is_empty()) {
                    p.insert("operation_mode".into(), Value::String(om.into()));
                }
                for k in ["material", "night_vision", "barrier", "bgm", "mask_enable", "mask_mode", "mask_materials"] {
                    if let Some(v) = args.get(k).filter(|v| !v.is_null()) {
                        p.insert(k.into(), v.clone());
                    }
                }
                return call_bridge_json(bridge, "genesis_set_tool", Value::Object(p), port, wid, 30.0, "http");
            }
            let call_args = args.get("args").cloned().unwrap_or_else(|| json!([]));
            call_bridge_json(
                bridge,
                "genesis_edit_blocks",
                json!({"op": act, "args": call_args}),
                port,
                wid,
                30.0,
                "http",
            )
        }

        "editor_ui_control" => {
            let act = arg_str(args, "action").unwrap_or("state").to_lowercase();
            if act == "state" {
                return call_bridge_json(bridge, "ui_get_state", json!({}), port, wid, 30.0, "http");
            }
            if act == "control_tree" {
                let max_depth = arg_opt_i64(args, "max_depth").unwrap_or(8);
                return call_bridge_json(
                    bridge,
                    "ui_get_control_tree",
                    json!({"max_depth": max_depth}),
                    port,
                    wid,
                    30.0,
                    "http",
                );
            }
            let mut p = Map::new();
            p.insert("action".into(), Value::String(act));
            p.insert("screen_name".into(), Value::String(arg_str(args, "screen_name").unwrap_or("").into()));
            p.insert("next_screen".into(), Value::String(arg_str(args, "next_screen").unwrap_or("").into()));
            p.insert("control_path".into(), Value::String(arg_str(args, "control_path").unwrap_or("").into()));
            p.insert("need_refresh".into(), Value::Bool(arg_bool(args, "need_refresh", true)));
            p.insert("args".into(), args.get("args").cloned().unwrap_or_else(|| json!([])));
            if let Some(pp) = arg_str(args, "project_path").filter(|s| !s.is_empty()) {
                p.insert("project_path".into(), Value::String(pp.into()));
            }
            for k in ["width", "height", "render_game", "render_hud", "scale_rule"] {
                if let Some(v) = args.get(k).filter(|v| !v.is_null()) {
                    p.insert(k.into(), v.clone());
                }
            }
            call_bridge_json(bridge, "ui_action", Value::Object(p), port, wid, 30.0, "http")
        }

        "editor_preset_control" => {
            let act = arg_str(args, "action").unwrap_or("list").to_lowercase();
            if act == "list" {
                return call_bridge_json(
                    bridge,
                    "preset_list",
                    json!({
                        "include_inner": arg_bool(args, "include_inner", false),
                        "include_templates": arg_bool(args, "include_templates", false),
                    }),
                    port,
                    wid,
                    30.0,
                    "http",
                );
            }
            let mut p = Map::new();
            p.insert("action".into(), Value::String(act));
            p.insert("preset_id".into(), Value::String(arg_str(args, "preset_id").unwrap_or("").into()));
            p.insert("object_id".into(), Value::String(arg_str(args, "object_id").unwrap_or("").into()));
            p.insert("attribute".into(), Value::String(arg_str(args, "attribute").unwrap_or("").into()));
            p.insert("value".into(), args.get("value").cloned().unwrap_or(Value::Null));
            p.insert("args".into(), args.get("args").cloned().unwrap_or_else(|| json!([])));
            if let Some(ap) = arg_str(args, "addon_path").filter(|s| !s.is_empty()) {
                p.insert("addon_path".into(), Value::String(ap.into()));
            }
            call_bridge_json(bridge, "preset_action", Value::Object(p), port, wid, 30.0, "http")
        }

        "editor_spark_vfx" => {
            let act = arg_str(args, "action").unwrap_or("refresh_materials");
            let call_args = args.get("args").cloned().unwrap_or_else(|| json!([]));
            call_bridge_json(
                bridge,
                "spark_action",
                json!({"action": act, "args": call_args}),
                port,
                wid,
                30.0,
                "http",
            )
        }

        "editor_call_rpc" => {
            let Some(plugin) = arg_str(args, "plugin") else {
                return err_json("plugin is required");
            };
            let Some(method) = arg_str(args, "method") else {
                return err_json("method is required");
            };
            let transport = arg_str(args, "transport").unwrap_or("http");
            call_bridge_json(
                bridge,
                "call_rpc",
                json!({
                    "plugin": plugin,
                    "method": method,
                    "args": args.get("args").cloned().unwrap_or_else(|| json!([])),
                    "kwargs": args.get("kwargs").cloned().unwrap_or_else(|| json!({})),
                    "await_result": arg_bool(args, "await_result", true),
                    "allow_unknown": arg_bool(args, "allow_unknown", false),
                }),
                port,
                wid,
                30.0,
                transport,
            )
        }

        "editor_inspect_api" => {
            call_bridge_json(
                bridge,
                "inspect_editor",
                json!({
                    "target": arg_str(args, "target").unwrap_or("controller:MC"),
                    "plugin": arg_str(args, "plugin").unwrap_or(""),
                    "attr_path": arg_str(args, "attr_path").unwrap_or(""),
                    "filter": arg_str(args, "filter").unwrap_or(""),
                    "include_private": arg_bool(args, "include_private", false),
                }),
                port,
                wid,
                30.0,
                "http",
            )
        }

        "editor_batch_execute" => {
            let Some(ops) = args.get("operations").filter(|v| v.is_array()) else {
                return err_json("operations array is required");
            };
            call_bridge_json(
                bridge,
                "batch_execute",
                json!({
                    "operations": ops,
                    "stop_on_error": arg_bool(args, "stop_on_error", true),
                    "undo_label": arg_str(args, "undo_label").unwrap_or("MCP Batch"),
                }),
                port,
                wid,
                60.0,
                "http",
            )
        }

        "editor_execute_python" => {
            let Some(code) = arg_str(args, "code") else {
                return err_json("code is required");
            };
            call_bridge_json(
                bridge,
                "execute_editor_python",
                json!({"code": code}),
                port,
                wid,
                60.0,
                "http",
            )
        }

        // B. Offline/Hybrid Studio Workspace Tools
        "studio_list_projects" => {
            let kind = arg_str(args, "kind").unwrap_or("all");
            let limit = arg_usize(args, "limit", 50);
            let all = list_studio_projects(None, kind);
            let total = all.len();
            let sliced: Vec<Value> = all.into_iter().take(limit).collect();
            json!({
                "ok": true,
                "total": total,
                "returned": sliced.len(),
                "projects": sliced,
            })
        }

        "studio_get_project" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            match resolve_project(proj, None) {
                Ok(dir) => {
                    let mut m = match get_project_details(&dir) {
                        Value::Object(o) => o,
                        _ => Map::new(),
                    };
                    m.insert("ok".into(), Value::Bool(true));
                    Value::Object(m)
                }
                Err(e) => err_json(e),
            }
        }

        "studio_launch_editor" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let replace_existing = arg_bool(args, "replace_existing", false);
            match resolve_project(proj, None)
                .and_then(|d| launch_editor_for_project(&d, None, replace_existing))
            {
                Ok(v) => v,
                Err(e) => err_json(e),
            }
        }

        "studio_list_pack_files" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let pk = arg_str(args, "pack_kind").unwrap_or("all");
            let sub = arg_str(args, "subpath").unwrap_or("");
            let pat = arg_str(args, "pattern").unwrap_or("*");
            let lim = arg_usize(args, "limit", 300);
            match resolve_project(proj, None)
                .and_then(|d| list_pack_files(&d, pk, sub, pat, lim).map(|f| (d, f)))
            {
                Ok((d, files)) => json!({
                    "ok": true,
                    "project_path": d.to_string_lossy(),
                    "count": files.len(),
                    "files": files,
                }),
                Err(e) => err_json(e),
            }
        }

        "studio_read_pack_file" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let Some(rel) = arg_str(args, "rel_path") else {
                return err_json("rel_path is required");
            };
            let max_chars = arg_usize(args, "max_chars", 120000);
            match resolve_project(proj, None).and_then(|d| read_pack_file(&d, rel, max_chars)) {
                Ok(Value::Object(mut m)) => {
                    m.insert("ok".into(), Value::Bool(true));
                    Value::Object(m)
                }
                Ok(v) => v,
                Err(e) => err_json(e),
            }
        }

        "studio_write_pack_file" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let Some(rel) = arg_str(args, "rel_path") else {
                return err_json("rel_path is required");
            };
            let Some(content) = arg_str(args, "content") else {
                return err_json("content is required");
            };
            let validate_bw = arg_bool(args, "validate_before_write", true);
            let reload_live = arg_bool(args, "reload_live_editor", false);

            let proj_dir = match resolve_project(proj, None) {
                Ok(d) => d,
                Err(e) => return err_json(e),
            };
            let warnings = if validate_bw {
                match prewrite_validate(&proj_dir, rel, content, None) {
                    Ok(w) => w,
                    Err(blocked_val) => return blocked_val,
                }
            } else {
                Vec::new()
            };

            let mut res = match write_pack_file(&proj_dir, rel, content, true) {
                Ok(Value::Object(m)) => m,
                Ok(v) => return v,
                Err(e) => return err_json(e),
            };
            res.insert("warnings".into(), Value::Array(warnings));
            if reload_live {
                let wid_str = proj_dir
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned());
                match bridge.call(
                    "reload_editor_resources",
                    json!({"target": "addon"}),
                    None,
                    wid_str.as_deref(),
                    30.0,
                    "http",
                ) {
                    Ok(lr) => {
                        res.insert("live_reload".into(), lr);
                    }
                    Err(e) => {
                        res.insert("live_reload_skipped".into(), Value::String(e.to_string()));
                    }
                }
            }
            Value::Object(res)
        }

        "studio_create_ui_screen" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let Some(screen_name) = arg_str(args, "screen_name") else {
                return err_json("screen_name is required");
            };
            let ns = arg_str(args, "namespace").filter(|s| !s.is_empty());
            let controls = args.get("controls").and_then(|v| v.as_object());
            let is_hud = arg_bool(args, "is_hud", false);
            let refresh_live = arg_bool(args, "refresh_live_ui", false);

            let proj_dir = match resolve_project(proj, None) {
                Ok(d) => d,
                Err(e) => return err_json(e),
            };
            let mut res = match create_ui_screen_json(&proj_dir, screen_name, ns, controls, is_hud) {
                Ok(Value::Object(m)) => m,
                Ok(v) => return v,
                Err(e) => return err_json(e),
            };
            if refresh_live {
                let wid_str = proj_dir
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned());
                match bridge.call(
                    "ui_action",
                    json!({"action": "refresh_json", "screen_name": screen_name}),
                    None,
                    wid_str.as_deref(),
                    30.0,
                    "http",
                ) {
                    Ok(r) => {
                        res.insert("live_ui_refresh".into(), r);
                    }
                    Err(e) => {
                        res.insert("live_ui_refresh_skipped".into(), Value::String(e.to_string()));
                    }
                }
            }
            Value::Object(res)
        }

        "studio_validate_project" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            match resolve_project(proj, None) {
                Ok(d) => {
                    let mut m = match validate_project(&d) {
                        Value::Object(o) => o,
                        _ => Map::new(),
                    };
                    m.insert("project_path".into(), Value::String(d.to_string_lossy().into_owned()));
                    Value::Object(m)
                }
                Err(e) => err_json(e),
            }
        }

        "studio_bump_version" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let bump = arg_str(args, "bump").unwrap_or("patch");
            let explicit = args.get("explicit_version").filter(|v| !v.is_null());
            let sync_live = arg_bool(args, "sync_live_level", true);

            let proj_dir = match resolve_project(proj, None) {
                Ok(d) => d,
                Err(e) => return err_json(e),
            };
            let mut res = match bump_pack_versions(&proj_dir, bump, explicit) {
                Ok(Value::Object(m)) => m,
                Ok(v) => return v,
                Err(e) => return err_json(e),
            };

            let mut synced_live: Vec<String> = Vec::new();
            if sync_live {
                let mut uuid_to_ver: HashMap<String, [u64; 3]> = HashMap::new();
                if let Some(uobj) = res.get("uuid_to_version").and_then(|v| v.as_object()) {
                    for (k, v) in uobj {
                        if let Some(trip) = parse_version_triplet(Some(v)) {
                            uuid_to_ver.insert(k.clone(), trip);
                        }
                    }
                }
                let proj_norm = canonical_clean(&proj_dir).to_string_lossy().to_lowercase();
                let proj_wid = proj_dir
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_default();
                for inst in bridge.list_instances(true) {
                    if inst.get("healthy").and_then(|v| v.as_bool()) != Some(true) {
                        continue;
                    }
                    let inst_wid = inst.get("work_id").and_then(|v| v.as_str()).unwrap_or("");
                    let inst_pp = inst.get("project_path").and_then(|v| v.as_str()).unwrap_or("");
                    let matched = inst_wid == proj_wid
                        || (!inst_pp.is_empty()
                            && canonical_clean(Path::new(inst_pp))
                                .to_string_lossy()
                                .to_lowercase()
                                == proj_norm);
                    if !matched {
                        continue;
                    }
                    if let Some(lvl) = inst.get("level_path").and_then(|v| v.as_str()) {
                        let lvl_dir = PathBuf::from(lvl);
                        if lvl_dir.is_dir()
                            && canonical_clean(&lvl_dir)
                                .to_string_lossy()
                                .to_lowercase()
                                != proj_norm
                        {
                            synced_live.extend(sync_world_pack_versions_in_dir(
                                &lvl_dir,
                                &uuid_to_ver,
                            ));
                        }
                    }
                }
            }
            res.insert(
                "synced_live_level_files".into(),
                Value::Array(synced_live.into_iter().map(Value::String).collect()),
            );
            Value::Object(res)
        }

        "studio_package_upload_zip" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let out_dir = arg_str(args, "output_dir").filter(|s| !s.is_empty()).map(PathBuf::from);
            let prefix = arg_str(args, "archive_prefix").filter(|s| !s.is_empty());
            let req_val = arg_bool(args, "require_validation_pass", true);
            let clean_old = arg_bool(args, "clean_old_zips", false);

            let proj_dir = match resolve_project(proj, None) {
                Ok(d) => d,
                Err(e) => return err_json(e),
            };
            if req_val {
                let audit = validate_project(&proj_dir);
                if audit.get("blocked").and_then(|v| v.as_bool()) == Some(true) {
                    return json!({
                        "ok": false,
                        "blocked": true,
                        "error": "Packaging blocked because project validation found errors. Fix them first or pass require_validation_pass=False.",
                        "validation": audit,
                    });
                }
            }
            match package_upload_zip(&proj_dir, out_dir.as_deref(), prefix, clean_old) {
                Ok(v) => v,
                Err(e) => err_json(e),
            }
        }

        "studio_checkpoint" => {
            let act = arg_str(args, "action").unwrap_or("list").to_lowercase();
            let proj_opt = match arg_str(args, "project").filter(|s| !s.is_empty()) {
                Some(p) => match resolve_project(p, None) {
                    Ok(d) => Some(d),
                    Err(e) => return err_json(e),
                },
                None => None,
            };
            match act.as_str() {
                "create" => {
                    let Some(d) = proj_opt else {
                        return err_json("create requires project");
                    };
                    let label = arg_str(args, "label").unwrap_or("");
                    match create_checkpoint(&d, label, None) {
                        Ok(v) => v,
                        Err(e) => err_json(e),
                    }
                }
                "list" => {
                    let cps = list_checkpoints(proj_opt.as_deref(), None);
                    json!({"ok": true, "count": cps.len(), "checkpoints": cps})
                }
                "diff" => {
                    let cp_id = arg_str(args, "checkpoint_id").unwrap_or("");
                    if cp_id.is_empty() {
                        return err_json("diff requires checkpoint_id");
                    }
                    match diff_checkpoint(cp_id, proj_opt.as_deref(), true, 200, None) {
                        Ok(Value::Object(mut m)) => {
                            m.insert("ok".into(), Value::Bool(true));
                            Value::Object(m)
                        }
                        Ok(v) => v,
                        Err(e) => err_json(e),
                    }
                }
                "restore" => {
                    let cp_id = arg_str(args, "checkpoint_id").unwrap_or("");
                    if cp_id.is_empty() {
                        return err_json("restore requires checkpoint_id");
                    }
                    let dry_run = arg_bool(args, "dry_run", true);
                    let rm_added = arg_bool(args, "remove_added_files", false);
                    let allow_cross = arg_bool(args, "allow_cross_project", false);
                    match restore_checkpoint(
                        cp_id,
                        proj_opt.as_deref(),
                        rm_added,
                        dry_run,
                        allow_cross,
                        None,
                    ) {
                        Ok(v) => v,
                        Err(e) => err_json(e),
                    }
                }
                _ => err_json(format!("Unknown checkpoint action '{act}'")),
            }
        }

        "studio_read_logs" => {
            let source = arg_str(args, "source").unwrap_or("sunshine");
            let tail = arg_usize(args, "tail", 120);
            let ft = arg_str(args, "filter_text").filter(|s| !s.is_empty());
            let lvl = arg_str(args, "level").filter(|s| !s.is_empty());
            match read_logs(source, tail, ft, lvl) {
                Ok(v) => v,
                Err(e) => err_json(e),
            }
        }

        "studio_patch_pack_file" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let Some(rel) = arg_str(args, "rel_path") else {
                return err_json("rel_path is required");
            };
            let Some(edits_arr) = args.get("edits").and_then(|v| v.as_array()) else {
                return err_json("edits must be a non-empty list of {target, replacement} objects");
            };
            let mut parsed_edits: Vec<PatchEdit> = Vec::with_capacity(edits_arr.len());
            for (idx, item) in edits_arr.iter().enumerate() {
                let Some(obj) = item.as_object() else {
                    return err_json(format!("Edit entry {idx} must be an object"));
                };
                let (Some(t), Some(r)) = (
                    obj.get("target").and_then(|v| v.as_str()),
                    obj.get("replacement").and_then(|v| v.as_str()),
                ) else {
                    return err_json(format!(
                        "Edit entry {idx} must contain 'target' and 'replacement'"
                    ));
                };
                parsed_edits.push(PatchEdit {
                    target: t.to_string(),
                    replacement: r.to_string(),
                    replace_all: obj
                        .get("replace_all")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false),
                });
            }
            let dry_run = arg_bool(args, "dry_run", false);
            let validate_bw = arg_bool(args, "validate_before_write", true);
            let reload_live = arg_bool(args, "reload_live_editor", false);

            let proj_dir = match resolve_project(proj, None) {
                Ok(d) => d,
                Err(e) => return err_json(e),
            };
            let mut preview = match patch_pack_file(&proj_dir, rel, &parsed_edits, true, None) {
                Ok(Value::Object(m)) => m,
                Ok(v) => return v,
                Err(e) => return err_json(e),
            };
            let new_content = preview
                .remove("new_content")
                .and_then(|v| v.as_str().map(|s| s.to_string()))
                .unwrap_or_default();
            let orig_sha = preview
                .get("original_sha256")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string());
            let diff_str = preview
                .get("diff")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string());

            let warnings = if validate_bw {
                match prewrite_validate(&proj_dir, rel, &new_content, diff_str.as_deref()) {
                    Ok(w) => w,
                    Err(blocked_val) => return blocked_val,
                }
            } else {
                Vec::new()
            };

            if dry_run {
                preview.insert("warnings".into(), Value::Array(warnings));
                return Value::Object(preview);
            }

            let mut res = match patch_pack_file(
                &proj_dir,
                rel,
                &parsed_edits,
                false,
                orig_sha.as_deref(),
            ) {
                Ok(Value::Object(mut m)) => {
                    m.remove("new_content");
                    m
                }
                Ok(v) => return v,
                Err(e) => return err_json(e),
            };
            res.insert("warnings".into(), Value::Array(warnings));
            if reload_live {
                let wid_str = proj_dir
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned());
                match bridge.call(
                    "reload_editor_resources",
                    json!({"target": "addon"}),
                    None,
                    wid_str.as_deref(),
                    30.0,
                    "http",
                ) {
                    Ok(lr) => {
                        res.insert("live_reload".into(), lr);
                    }
                    Err(e) => {
                        res.insert("live_reload_skipped".into(), Value::String(e.to_string()));
                    }
                }
            }
            Value::Object(res)
        }

        "studio_analyze_project" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            match resolve_project(proj, None) {
                Ok(d) => {
                    let mut m = match analyze_project_references(&d) {
                        Value::Object(o) => o,
                        _ => Map::new(),
                    };
                    m.insert("project_path".into(), Value::String(d.to_string_lossy().into_owned()));
                    Value::Object(m)
                }
                Err(e) => err_json(e),
            }
        }

        "studio_search_project" => {
            let Some(query) = arg_str(args, "query") else {
                return err_json("query is required");
            };
            let scope = arg_str(args, "scope").unwrap_or("project");
            let proj_dir = if scope == "project" {
                match arg_str(args, "project").filter(|s| !s.is_empty()) {
                    Some(p) => match resolve_project(p, None) {
                        Ok(d) => Some(d),
                        Err(e) => return err_json(e),
                    },
                    None => None,
                }
            } else {
                None
            };
            let use_regex = arg_bool(args, "regex", false);
            let case_sens = arg_bool(args, "case_sensitive", false);
            let fglob = arg_str(args, "file_glob").unwrap_or("*");
            let max_m = arg_usize(args, "max_matches", 80);
            match search_project_files(
                query,
                proj_dir.as_deref(),
                scope,
                use_regex,
                case_sens,
                fglob,
                max_m,
            ) {
                Ok(v) => v,
                Err(e) => err_json(e),
            }
        }

        "studio_inspect_level_dat" => {
            let Some(proj) = arg_str(args, "project") else {
                return err_json("project is required");
            };
            let inc_all = arg_bool(args, "include_all_tags", false);
            match resolve_project(proj, None)
                .and_then(|d| read_bedrock_level_dat(&d.join("level.dat"), inc_all))
            {
                Ok(v) => v,
                Err(e) => err_json(e),
            }
        }

        "studio_playtest_config" => {
            let act = arg_str(args, "action")
                .unwrap_or("list_cppconfigs")
                .to_lowercase();
            match act.as_str() {
                "list_cppconfigs" => {
                    let lim = arg_usize(args, "limit", 20);
                    list_playtest_configs(None, lim)
                }
                "work_settings" => {
                    let proj = arg_str(args, "project").unwrap_or("");
                    if proj.is_empty() {
                        return err_json("work_settings requires project");
                    }
                    let proj_dir = match resolve_project(proj, None) {
                        Ok(d) => d,
                        Err(e) => return err_json(e),
                    };
                    let settings = args.get("settings").and_then(|v| v.as_object());
                    let adds: Option<Vec<String>> = args
                        .get("add_coop_components")
                        .and_then(|v| v.as_array())
                        .map(|a| {
                            a.iter()
                                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                                .collect()
                        });
                    let rems: Option<Vec<String>> = args
                        .get("remove_coop_components")
                        .and_then(|v| v.as_array())
                        .map(|a| {
                            a.iter()
                                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                                .collect()
                        });
                    match update_work_test_settings(
                        &proj_dir,
                        settings,
                        adds.as_deref(),
                        rems.as_deref(),
                    ) {
                        Ok(v) => v,
                        Err(e) => err_json(e),
                    }
                }
                _ => err_json(format!(
                    "Unknown action '{act}'. Use 'list_cppconfigs' or 'work_settings'."
                )),
            }
        }

        "studio_parse_errors" => {
            let source = arg_str(args, "source").unwrap_or("modpc_error");
            let max_items = arg_usize(args, "max_items", 50);
            match parse_log_errors(source, 8 * 1024 * 1024, max_items, None) {
                Ok(v) => v,
                Err(e) => err_json(e),
            }
        }

        other => err_json(format!("Unknown MCP tool '{other}'")),
    }
}
