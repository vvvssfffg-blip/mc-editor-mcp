mod analyzer;
mod bedrock_nbt;
mod bridge_client;
mod checkpoints;
mod logs_and_process;
mod mcp_tools;
mod playtest;
mod util;
mod validator;
mod workspace;

use std::io::{self, BufRead, BufWriter, Write};

use serde_json::{json, Value};

use crate::bridge_client::EditorBridgeClient;
use crate::mcp_tools::{
    dispatch_tool, list_resource_templates, list_resources, list_tools, read_resource,
};

const SERVER_NAME: &str = "mc-editor-mcp";
const SERVER_VERSION: &str = env!("CARGO_PKG_VERSION");
const SERVER_INSTRUCTIONS: &str = "High-performance Rust MCP server for operating the local NetEase Minecraft Editor (MCStudio / MC_Editor.exe). Supports live editor control via MC_MCP_Bridge (camera, commands, Genesis terrain, Uluru UI, Preset, Spark VFX/models, screenshots, undo/redo, batch, Sunshine RPC) and direct workspace management (projects, pack files, surgical patching, cross-reference analysis, Bedrock level.dat NBT, playtest config, log error parser, checkpoints/diffs, NetEase validation, version bumps, upload zip packaging).";

fn write_jsonrpc(out: &mut BufWriter<io::StdoutLock<'_>>, msg: &Value) -> io::Result<()> {
    let line = serde_json::to_string(msg)?;
    out.write_all(line.as_bytes())?;
    out.write_all(b"\n")?;
    out.flush()
}

fn handle_request(bridge: &EditorBridgeClient, req: &Value) -> Option<Value> {
    let id = req.get("id").cloned();
    let method = req.get("method").and_then(|v| v.as_str()).unwrap_or("");
    let params = req.get("params").cloned().unwrap_or_else(|| json!({}));

    // Notifications (no id) require no response
    if id.is_none() {
        return None;
    }
    let req_id = id.unwrap();

    match method {
        "initialize" => {
            let client_ver = params
                .get("protocolVersion")
                .and_then(|v| v.as_str())
                .unwrap_or("2024-11-05");
            Some(json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_ver,
                    "capabilities": {
                        "tools": { "listChanged": false },
                        "resources": { "subscribe": false, "listChanged": false },
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                    "instructions": SERVER_INSTRUCTIONS,
                }
            }))
        }
        "ping" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {}
        })),
        "tools/list" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": list_tools(),
            }
        })),
        "tools/call" => {
            let tool_name = params.get("name").and_then(|v| v.as_str()).unwrap_or("");
            let arguments = params
                .get("arguments")
                .cloned()
                .unwrap_or_else(|| json!({}));
            let text = dispatch_tool(bridge, tool_name, &arguments);
            Some(json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{
                        "type": "text",
                        "text": text,
                    }],
                    "isError": false,
                }
            }))
        }
        "resources/list" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "resources": list_resources(),
            }
        })),
        "resources/templates/list" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "resourceTemplates": list_resource_templates(),
            }
        })),
        "resources/read" => {
            let uri = params.get("uri").and_then(|v| v.as_str()).unwrap_or("");
            match read_resource(bridge, uri) {
                Ok(res) => Some(json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": res,
                })),
                Err(e) => Some(json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": e,
                    }
                })),
            }
        }
        "prompts/list" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "prompts": [],
            }
        })),
        other => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": format!("Method not found: {other}"),
            }
        })),
    }
}

fn main() {
    let bridge = EditorBridgeClient::new(None);
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());

    for line_res in stdin.lock().lines() {
        let Ok(line) = line_res else {
            break;
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(e) => {
                let err_resp = json!({
                    "jsonrpc": "2.0",
                    "id": Value::Null,
                    "error": {
                        "code": -32700,
                        "message": format!("Parse error: {e}"),
                    }
                });
                let _ = write_jsonrpc(&mut out, &err_resp);
                continue;
            }
        };
        if let Some(resp) = handle_request(&bridge, &req) {
            if write_jsonrpc(&mut out, &resp).is_err() {
                break;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use tempfile::tempdir;

    fn write_manifest(pack_dir: &Path, pack_type: &str, uuid_str: &str, ver: [u64; 3]) {
        std::fs::create_dir_all(pack_dir).unwrap();
        let mf = json!({
            "format_version": 2,
            "header": {"name": pack_dir.file_name().unwrap().to_string_lossy(), "description": "t", "uuid": uuid_str, "version": ver},
            "modules": [{"type": pack_type, "uuid": format!("{}1", &uuid_str[..uuid_str.len()-1]), "version": ver}],
        });
        std::fs::write(pack_dir.join("manifest.json"), serde_json::to_string_pretty(&mf).unwrap()).unwrap();
    }

    fn assert_arrays_have_items(schema: &Value, path: &str) {
        match schema {
            Value::Object(map) => {
                if map.get("type").and_then(|v| v.as_str()) == Some("array") {
                    assert!(map.contains_key("items"), "Array schema at {path} missing 'items'");
                }
                for (k, v) in map {
                    assert_arrays_have_items(v, &format!("{path}.{k}"));
                }
            }
            Value::Array(arr) => {
                for (i, v) in arr.iter().enumerate() {
                    assert_arrays_have_items(v, &format!("{path}[{i}]"));
                }
            }
            _ => {}
        }
    }

    #[test]
    fn test_all_41_tools_strict_json_schema_and_resources() {
        let tools = list_tools();
        assert_eq!(tools.len(), 41);
        for t in &tools {
            let name = t["name"].as_str().unwrap();
            assert_arrays_have_items(&t["inputSchema"], name);
        }
        let resources = list_resources();
        assert_eq!(resources.len(), 2);
        let templates = list_resource_templates();
        assert_eq!(templates.len(), 1);
        assert_eq!(templates[0]["uriTemplate"], "mc-editor://logs/{source}");
    }

    #[test]
    fn test_validator_py27_whitelist_modmain_and_bom() {
        // Valid PEP 263 + br"" + slice ellipsis + official @Mod.Binding modMain.py
        let modmain = concat!(
            "# -*- coding: utf-8 -*-\n",
            "from mod.common.mod import Mod\n",
            "import mod.server.extraServerApi as serverApi\n",
            "import mod.client.extraClientApi as clientApi\n",
            "@Mod.Binding(name='demo', version='1.0.0')\n",
            "class DemoMod(object):\n",
            "    @Mod.InitServer()\n",
            "    def init_srv(self):\n",
            "        serverApi.RegisterSystem('demo', 'S', 'demo.srv.S')\n",
            "    @Mod.InitClient()\n",
            "    def init_cli(self):\n",
            "        clientApi.RegisterSystem('demo', 'C', 'demo.cli.C')\n",
        );
        let modmain_issues = validator::validate_python_source(modmain, "behavior_pack_a/demo/modMain.py", None, None);
        assert!(modmain_issues.is_empty(), "Unexpected modMain issues: {modmain_issues:?}");

        // Wrong-hook cross-side import in modMain.py MUST still be flagged
        let bad_modmain = concat!(
            "# -*- coding: utf-8 -*-\n",
            "from mod.common.mod import Mod\n",
            "@Mod.Binding(name='demo', version='1.0.0')\n",
            "class DemoMod(object):\n",
            "    @Mod.InitServer()\n",
            "    def init_srv(self):\n",
            "        import mod.client.extraClientApi as clientApi\n",
        );
        let bad_mm_rules: Vec<String> = validator::validate_python_source(bad_modmain, "behavior_pack_a/demo/modMain.py", None, None)
            .into_iter()
            .map(|i| i["rule"].as_str().unwrap().to_string())
            .collect();
        assert!(bad_mm_rules.iter().any(|r| r == "MODSDK-CROSS-SIDE"), "Expected MODSDK-CROSS-SIDE in {bad_mm_rules:?}");

        let good = "#!/usr/bin/env python\n# -*- coding: utf-8 -*-\nfrom math import sin\nraw = br'ok'\ndef f(a):\n    return a[...]\n";
        assert!(validator::validate_python_source(good, "behavior_pack_a/scripts/server/ok.py", None, None).is_empty());

        // BOM reports PY-ENCODING-BOM without misleading PY-CODING-HEADER
        let bom_py = "\u{feff}# -*- coding: utf-8 -*-\nx = 1\n";
        let bom_rules: Vec<String> = validator::validate_python_source(bom_py, "a.py", None, None)
            .into_iter()
            .map(|i| i["rule"].as_str().unwrap().to_string())
            .collect();
        assert!(bom_rules.iter().any(|r| r == "PY-ENCODING-BOM"));
        assert!(!bom_rules.iter().any(|r| r == "PY-CODING-HEADER"));

        // Bad Py3 constructs + exact whitelist + cross-side
        let bad = concat!(
            "# -*- coding: utf-8 -*-\n",
            "import collections.abc\n",
            "import preset.controller.presetApi\n",
            "from mod import client\n",
            "class C(metaclass=type):\n",
            "    pass\n",
            "def g(a, /, *, b=1):\n",
            "    n = 1_000\n",
            "    s = f'{a}'\n",
            "    r = rb'bad'\n",
            "    print(a, end='')\n",
            "    x = ...\n",
            "    super()\n",
            "    return fn(*a, *b)\n",
        );
        let rules: std::collections::HashSet<String> = validator::validate_python_source(
            bad,
            "behavior_pack_a/scripts/server/bad.py",
            None,
            None,
        )
        .into_iter()
        .map(|i| i["rule"].as_str().unwrap().to_string())
        .collect();
        for exp in [
            "MODSDK-IMPORT-WHITELIST",
            "MODSDK-CROSS-SIDE",
            "PY27-CLASS-KEYWORD",
            "PY27-POSONLY",
            "PY27-KWONLY",
            "PY27-NUM-UNDERSCORE",
            "PY27-FSTRING",
            "PY27-RB-PREFIX",
            "PY27-PRINT-KWARG",
            "PY27-ELLIPSIS",
            "PY27-SUPER-ZERO-ARG",
            "PY27-CALL-UNPACK",
        ] {
            assert!(rules.contains(exp), "Missing rule {exp} in {rules:?}");
        }
    }

    #[test]
    fn test_patch_crlf_gbk_overlap_ui_bump_zip_and_checkpoints() {
        let dir = tempdir().unwrap();
        let proj = dir.path().join("proj");
        let bp = proj.join("behavior_packs").join("main");
        let rp = proj.join("resource_packs").join("main");
        write_manifest(&bp, "data", "11111111-1111-1111-1111-111111111110", [1, 0, 0]);
        write_manifest(&rp, "resources", "22222222-2222-2222-2222-222222222220", [1, 0, 0]);

        // CRLF patch + simultaneous non-overlapping edits
        let py_rel = "behavior_packs/main/demo/s.py";
        std::fs::create_dir_all(proj.join("behavior_packs/main/demo")).unwrap();
        std::fs::write(proj.join(py_rel), b"# -*- coding: utf-8 -*-\r\nA = 1\r\nB = 2\r\n").unwrap();
        let p_res = workspace::patch_pack_file(
            &proj,
            py_rel,
            &[
                workspace::PatchEdit { target: "A = 1\n".into(), replacement: "B = 2\n".into(), replace_all: false },
                workspace::PatchEdit { target: "B = 2\n".into(), replacement: "C = 3\n".into(), replace_all: false },
            ],
            false,
            None,
        ).unwrap();
        assert_eq!(p_res["ok"], true);
        assert_eq!(std::fs::read(proj.join(py_rel)).unwrap(), b"# -*- coding: utf-8 -*-\r\nB = 2\r\nC = 3\r\n");

        // GBK file refused without corruption
        let gbk_rel = "behavior_packs/main/demo/gbk.txt";
        let (gbk_bytes, _, _) = encoding_rs::GB18030.encode("中文测试");
        std::fs::write(proj.join(gbk_rel), &*gbk_bytes).unwrap();
        assert!(workspace::patch_pack_file(
            &proj,
            gbk_rel,
            &[workspace::PatchEdit { target: "a".into(), replacement: "b".into(), replace_all: false }],
            false,
            None,
        ).is_err());

        // UI smart mounting + namespace validation
        assert!(workspace::create_ui_screen_json(&proj, "ok_ui", Some("bad ns!"), None, false).is_err());
        let ctrls = json!({
            "tpl": {"type": "button", "label": "$txt"},
            "child_btn": {"type": "button"},
            "panel_bg": {"type": "panel", "controls": [{"child_btn@shop_ns.child_btn": {}}]}
        });
        let ui_res = workspace::create_ui_screen_json(&proj, "shop", Some("shop_ns"), ctrls.as_object(), false).unwrap();
        let ui_doc: Value = serde_json::from_str(&std::fs::read_to_string(ui_res["ui_file"].as_str().unwrap()).unwrap()).unwrap();
        assert_eq!(ui_doc["root_panel"]["controls"], json!([{"panel_bg@shop_ns.panel_bg": {}}]));

        // Bump version + upload zip with unique roots for same-named packs
        let bump = workspace::bump_pack_versions(&proj, "patch", None).unwrap();
        assert_eq!(bump["new_version"], json!([1, 0, 1]));
        let pkg = workspace::package_upload_zip(&proj, Some(&dir.path().join("zips")), None, false).unwrap();
        assert_eq!(pkg["pack_roots"], json!(["behavior_pack_main", "resource_pack_main"]));
        assert_eq!(pkg["testzip_passed"], true);
        assert!(pkg["dir_count"].as_u64().unwrap() >= 3);
        assert_eq!(pkg["structure_warnings"].as_array().unwrap().len(), 2);

        // Checkpoint create -> modify -> diff -> restore
        let cp_root = dir.path().join("cps");
        let cp = checkpoints::create_checkpoint(&proj, "v1", Some(&cp_root)).unwrap();
        let cp_id = cp["checkpoint_id"].as_str().unwrap();
        std::fs::write(proj.join(py_rel), b"# -*- coding: utf-8 -*-\nMODIFIED = 99\n").unwrap();
        let diff = checkpoints::diff_checkpoint(cp_id, Some(&proj), true, 200, Some(&cp_root)).unwrap();
        assert_eq!(diff["changed"], true);
        assert_eq!(diff["modified_count"], 1);
        let rest = checkpoints::restore_checkpoint(cp_id, Some(&proj), false, false, false, Some(&cp_root)).unwrap();
        assert_eq!(rest["ok"], true);
        assert_eq!(std::fs::read(proj.join(py_rel)).unwrap(), b"# -*- coding: utf-8 -*-\r\nB = 2\r\nC = 3\r\n");
    }

    #[test]
    fn test_bedrock_nbt_playtest_gbk_errors_and_analyzer() {
        let dir = tempdir().unwrap();
        // Synthetic Little-Endian Bedrock level.dat with NaN, tiny double, and gamerules
        fn nbt_str(s: &str) -> Vec<u8> {
            let mut v = (s.len() as u16).to_le_bytes().to_vec();
            v.extend_from_slice(s.as_bytes());
            v
        }
        let mut payload = vec![10u8];
        payload.extend_from_slice(&nbt_str(""));
        payload.push(8); payload.extend_from_slice(&nbt_str("LevelName")); payload.extend_from_slice(&nbt_str("RustWorld"));
        payload.push(3); payload.extend_from_slice(&nbt_str("SpawnX")); payload.extend_from_slice(&10i32.to_le_bytes());
        payload.push(5); payload.extend_from_slice(&nbt_str("nan_f")); payload.extend_from_slice(&f32::NAN.to_le_bytes());
        payload.push(6); payload.extend_from_slice(&nbt_str("tiny_d")); payload.extend_from_slice(&1e-9f64.to_le_bytes());
        payload.push(0);
        let mut raw = Vec::new();
        raw.extend_from_slice(&10u32.to_le_bytes());
        raw.extend_from_slice(&(payload.len() as u32).to_le_bytes());
        raw.extend_from_slice(&payload);
        let ld = dir.path().join("level.dat");
        std::fs::write(&ld, &raw).unwrap();
        let parsed = bedrock_nbt::read_bedrock_level_dat(&ld, true).unwrap();
        assert_eq!(parsed["summary"]["level_name"], "RustWorld");
        assert_eq!(parsed["all_tags"]["nan_f"], "NaN");
        assert!((parsed["all_tags"]["tiny_d"].as_f64().unwrap() - 1e-9).abs() < 1e-12);

        // GBK log with SyntaxError (no ', in ...') & colonless AssertionError
        let log_txt = concat!(
            "2026-12-08 10:00:01 [ERROR] 中文路径: 测试用户(中文路径)\n",
            "2026-12-08 10:00:02 Traceback (most recent call last):\n",
            "2026-12-08 10:00:03   File \"mod/bad.py\", line 15\n",
            "2026-12-08 10:00:04     if True\n",
            "2026-12-08 10:00:05           ^\n",
            "2026-12-08 10:00:06 SyntaxError: invalid syntax\n",
            "Traceback (most recent call last):\n",
            "  File \"mod/a.py\", line 9, in check\n",
            "    assert False\n",
            "AssertionError\n",
        );
        let (gbk_log, _, _) = encoding_rs::GB18030.encode(log_txt);
        let log_p = dir.path().join("modpc.log");
        std::fs::write(&log_p, &*gbk_log).unwrap();
        let err_out = playtest::parse_log_errors("modpc_error", 1024 * 1024, 20, Some(&log_p)).unwrap();
        assert_eq!(err_out["traceback_count"], 2);
        assert_eq!(err_out["tracebacks"][0]["exception_type"], "SyntaxError");
        assert_eq!(err_out["tracebacks"][0]["last_frame"]["line"], 15);
        assert_eq!(err_out["tracebacks"][1]["exception_type"], "AssertionError");

        // Cross-reference analyzer with decoupled RegisterSystem & JSONC /* */
        let proj = dir.path().join("audit_proj");
        let bp = proj.join("behavior_pack_x");
        let rp = proj.join("resource_pack_x");
        write_manifest(&bp, "data", "33333333-3333-3333-3333-333333333330", [1, 0, 0]);
        write_manifest(&rp, "resources", "44444444-4444-4444-4444-444444444440", [1, 0, 0]);
        std::fs::create_dir_all(bp.join("pkg")).unwrap();
        std::fs::write(bp.join("pkg/srv.py"), "# -*- coding: utf-8 -*-\nclass Srv(object):\n    def f(self):\n        print \"py27\"\n").unwrap();
        std::fs::write(bp.join("pkg/reg.py"), "# -*- coding: utf-8 -*-\napi.RegisterSystem('x', 'S', 'pkg.srv.Srv')\n").unwrap();
        std::fs::create_dir_all(rp.join("ui/sub")).unwrap();
        std::fs::write(rp.join("ui/sub/c.json"), r#"/* block */ {"namespace":"c","a@b":{"type":"panel"},"b@a":{"type":"panel"}}"#).unwrap();
        let audit = analyzer::analyze_project_references(&proj);
        assert_eq!(audit["summary"]["registered_systems"].as_array().unwrap().len(), 1);
        assert_eq!(audit["summary"]["registered_systems"][0]["class_found"], true);
        let cycle_cnt = audit["broken_references"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|b| b["category"] == "ui_circular_inherit")
            .count();
        assert_eq!(cycle_cnt, 1);

        // Regression test: imported module constants in RegisterSystem + NetEase built-in custom shield controller
        std::fs::write(
            bp.join("pkg/cfg.py"),
            "# -*- coding: utf-8 -*-\nNS = 'DemoNs'\nSRV_NAME = 'DemoSrv'\nSRV_CLS = 'pkg.srv.Srv'\n",
        )
        .unwrap();
        std::fs::write(
            bp.join("pkg/reg_const.py"),
            "# -*- coding: utf-8 -*-\nimport cfg\napi.RegisterSystem(cfg.NS, cfg.SRV_NAME, cfg.SRV_CLS)\n",
        )
        .unwrap();
        std::fs::create_dir_all(rp.join("attachables")).unwrap();
        std::fs::create_dir_all(rp.join("models/entity")).unwrap();
        std::fs::create_dir_all(rp.join("textures/entity")).unwrap();
        std::fs::write(
            rp.join("models/entity/custom_shield.geo.json"),
            r#"{"format_version":"1.16.0","minecraft:geometry":[{"description":{"identifier":"geometry.custom_shield","texture_width":128,"texture_height":128},"bones":[{"name":"shield","binding":"q.item_slot_to_bone_name(c.item_slot)","cubes":[{"origin":[-1,0,-1],"size":[2,2,2],"uv":[0,0]}]}]}]}"#,
        )
        .unwrap();
        std::fs::write(rp.join("textures/entity/custom_shield.png"), b"\x89PNG\r\n\x1a\n").unwrap();
        std::fs::write(
            rp.join("attachables/custom_shield.json"),
            r#"{"format_version":"1.10.0","minecraft:attachable":{"description":{"identifier":"demo:shield","materials":{"default":"entity_alphatest"},"textures":{"default":"textures/entity/custom_shield"},"geometry":{"default":"geometry.custom_shield"},"animations":{"wield":"controller.animation.default_custom_shield.wield"},"scripts":{"animate":["wield"]},"render_controllers":["controller.render.item_default"]}}}"#,
        )
        .unwrap();
        let audit2 = analyzer::analyze_project_references(&proj);
        let reg_sys = audit2["summary"]["registered_systems"].as_array().unwrap();
        assert!(
            reg_sys.iter().any(|s| s["namespace"] == "DemoNs"
                && s["system_name"] == "DemoSrv"
                && s["cls_path"] == "pkg.srv.Srv"
                && s["class_found"] == true),
            "Expected RegisterSystem via imported module constants to resolve: {:?}",
            reg_sys
        );
        let shield_broken = audit2["broken_references"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|b| b["target"] == "controller.animation.default_custom_shield.wield")
            .count();
        assert_eq!(shield_broken, 0, "Built-in NetEase shield controller must not be flagged broken");
    }
}
