use std::collections::HashMap;
use std::fs::File;
use std::io::{BufRead, BufReader, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use regex::Regex;
use serde_json::{json, Map, Value};
use walkdir::WalkDir;

use crate::logs_and_process::find_latest_log;
use crate::util::{
    decode_log_line, file_mtime_secs, get_default_game_config_root, read_json_safe,
};
use crate::workspace::assert_not_protected_mc_junction;

#[derive(Clone, Copy)]
enum KeyType {
    Bool,
    Int,
    Str,
}

const ALLOWED_WORK_TEST_KEYS: &[(&str, KeyType)] = &[
    ("TestAllowCheat", KeyType::Bool),
    ("TestAlwaysDay", KeyType::Bool),
    ("TestBonusChest", KeyType::Bool),
    ("TestCommandBlocksEnabled", KeyType::Bool),
    ("TestCppGameMode", KeyType::Int),
    ("TestCppMapType", KeyType::Int),
    ("TestDaylightCycle", KeyType::Bool),
    ("TestDifficulty", KeyType::Int),
    ("TestEntitiesDropLoot", KeyType::Bool),
    ("TestExperimentalBiomes", KeyType::Bool),
    ("TestExperimentalHoliday", KeyType::Bool),
    ("TestExperimentalModding", KeyType::Bool),
    ("TestGenerateBuildings", KeyType::Bool),
    ("TestIsHardcore", KeyType::Bool),
    ("TestKeepInventory", KeyType::Bool),
    ("TestMobGriefing", KeyType::Bool),
    ("TestMobSpawn", KeyType::Bool),
    ("TestRandomTickSpeed", KeyType::Int),
    ("TestRenderEngine", KeyType::Int),
    ("TestSeed", KeyType::Str),
    ("TestStartWithMap", KeyType::Bool),
    ("TestWeatherCycle", KeyType::Bool),
];

pub fn list_playtest_configs(config_root: Option<&Path>, limit: usize) -> Value {
    let root = config_root
        .map(PathBuf::from)
        .unwrap_or_else(get_default_game_config_root);
    if !root.is_dir() {
        return json!({
            "ok": true,
            "config_root": root.to_string_lossy(),
            "count": 0,
            "configs": [],
        });
    }

    let mut files: Vec<PathBuf> = WalkDir::new(&root)
        .into_iter()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_type().is_file())
        .map(|e| e.into_path())
        .filter(|p| {
            p.extension()
                .and_then(|s| s.to_str())
                .map(|e| e.eq_ignore_ascii_case("cppconfig"))
                .unwrap_or(false)
        })
        .collect();
    files.sort_by(|a, b| {
        file_mtime_secs(b)
            .partial_cmp(&file_mtime_secs(a))
            .unwrap_or(std::cmp::Ordering::Equal)
    });

    let cap = limit.clamp(1, 100);
    let mut configs: Vec<Value> = Vec::new();
    for f in files.into_iter().take(cap) {
        let Some(Value::Object(data)) = read_json_safe(&f) else {
            continue;
        };
        let wi = data
            .get("world_info")
            .and_then(|v| v.as_object())
            .cloned()
            .unwrap_or_default();
        let ri = data
            .get("room_info")
            .and_then(|v| v.as_object())
            .cloned()
            .unwrap_or_default();
        let mut components: Vec<Value> = Vec::new();
        if let Some(comp_dict) = data
            .get("LocalComponentPathsDict")
            .and_then(|v| v.as_object())
        {
            for (cid, cinfo) in comp_dict {
                let wp = cinfo
                    .as_object()
                    .and_then(|o| o.get("work_path"))
                    .cloned()
                    .unwrap_or(Value::Null);
                components.push(json!({"id": cid, "work_path": wp}));
            }
        }
        let stem = f
            .file_stem()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        let level_id = wi
            .get("level_id")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string())
            .unwrap_or(stem);
        let multiplayer = ri
            .get("muiltClient")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);

        configs.push(json!({
            "file": f.to_string_lossy(),
            "level_id": level_id,
            "world_name": wi.get("name").cloned().unwrap_or(Value::Null),
            "game_version": data.get("version").cloned().unwrap_or(Value::Null),
            "main_component_id": data.get("MainComponentId").cloned().unwrap_or(Value::Null),
            "components": components,
            "game_type": wi.get("game_type").cloned().unwrap_or(Value::Null),
            "difficulty": wi.get("difficulty").cloned().unwrap_or(Value::Null),
            "cheat": wi.get("cheat").cloned().unwrap_or(Value::Null),
            "cheat_info": wi.get("cheat_info").cloned().unwrap_or(Value::Null),
            "multiplayer": multiplayer,
            "last_play_time": data.get("last_play_time").cloned().unwrap_or(Value::Null),
            "mtime": file_mtime_secs(&f),
        }));
    }

    json!({
        "ok": true,
        "config_root": root.to_string_lossy(),
        "count": configs.len(),
        "configs": configs,
    })
}

pub fn update_work_test_settings(
    project_dir: &Path,
    settings: Option<&Map<String, Value>>,
    add_coop_components: Option<&[String]>,
    remove_coop_components: Option<&[String]>,
) -> Result<Value, String> {
    assert_not_protected_mc_junction(project_dir)?;
    let cfg_path = project_dir.join("work.mcscfg");
    if !cfg_path.is_file() {
        return Err(format!(
            "work.mcscfg not found in project: {}",
            project_dir.display()
        ));
    }

    let Some(Value::Object(mut data)) = read_json_safe(&cfg_path) else {
        return Err(format!("Unexpected work.mcscfg format in {}", cfg_path.display()));
    };

    let mut changed = Map::new();
    if let Some(smap) = settings {
        for (k, v) in smap {
            let Some((_, expected_t)) = ALLOWED_WORK_TEST_KEYS.iter().find(|(ak, _)| *ak == k)
            else {
                let allowed: Vec<&str> = ALLOWED_WORK_TEST_KEYS.iter().map(|(ak, _)| *ak).collect();
                return Err(format!(
                    "Unsupported work.mcscfg test key '{k}'. Allowed: {}",
                    allowed.join(", ")
                ));
            };
            match expected_t {
                KeyType::Bool => {
                    if !v.is_boolean() {
                        return Err(format!("Key '{k}' expects bool"));
                    }
                }
                KeyType::Int => {
                    if !(v.is_i64() || v.is_u64()) || v.is_boolean() {
                        return Err(format!("Key '{k}' expects int"));
                    }
                }
                KeyType::Str => {
                    if !v.is_string() {
                        return Err(format!("Key '{k}' expects str"));
                    }
                }
            }
            data.insert(k.clone(), v.clone());
            changed.insert(k.clone(), v.clone());
        }
    }

    let mut select_list: Vec<String> = data
        .get("SelectComponents")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect()
        })
        .unwrap_or_default();

    if let Some(adds) = add_coop_components {
        if !adds.is_empty() {
            for cid in adds {
                let s = cid.trim().to_string();
                if !s.is_empty() && !select_list.contains(&s) {
                    select_list.push(s);
                }
            }
            let val = Value::Array(select_list.iter().cloned().map(Value::String).collect());
            data.insert("SelectComponents".into(), val.clone());
            changed.insert("SelectComponents".into(), val);
        }
    }

    if let Some(rems) = remove_coop_components {
        if !rems.is_empty() {
            let rem_set: std::collections::HashSet<&str> = rems.iter().map(|s| s.trim()).collect();
            select_list.retain(|c| !rem_set.contains(c.as_str()));
            let val = Value::Array(select_list.iter().cloned().map(Value::String).collect());
            data.insert("SelectComponents".into(), val.clone());
            changed.insert("SelectComponents".into(), val);
        }
    }

    if !changed.is_empty() {
        let out = serde_json::to_string_pretty(&Value::Object(data.clone()))
            .map_err(|e| format!("JSON serialize error: {e}"))?
            + "\n";
        std::fs::write(&cfg_path, out.as_bytes())
            .map_err(|e| format!("Failed writing {}: {e}", cfg_path.display()))?;
    }

    let mut cur_settings = Map::new();
    for (k, _) in ALLOWED_WORK_TEST_KEYS {
        if let Some(v) = data.get(*k) {
            cur_settings.insert((*k).to_string(), v.clone());
        }
    }

    Ok(json!({
        "ok": true,
        "file": cfg_path.to_string_lossy(),
        "updated": !changed.is_empty(),
        "changed": Value::Object(changed),
        "current_test_settings": Value::Object(cur_settings),
        "select_components": select_list,
    }))
}

struct ErrorRegexes {
    tb_start: Regex,
    tb_frame: Regex,
    leading_prefix: Regex,
    exc_line: Regex,
    generic_colon_exc: Regex,
    engine_err: Regex,
    leading_ts: Regex,
}

fn error_regexes() -> &'static ErrorRegexes {
    static RE: OnceLock<ErrorRegexes> = OnceLock::new();
    RE.get_or_init(|| ErrorRegexes {
        tb_start: Regex::new(r"Traceback \(most recent call last\):").unwrap(),
        tb_frame: Regex::new(r#"File "([^"]+)", line (\d+)(?:, in (.+))?"#).unwrap(),
        leading_prefix: Regex::new(
            r"^(?:\[?\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\]?[ \t](?:(?:\[[A-Za-z0-9_.-]+\]|[A-Za-z0-9_.-]+[ \t]+(?:ERROR|WARN(?:ING)?|INFO|DEBUG|CRITICAL))(?:[ \t]*[:|-])?[ \t])?)",
        )
        .unwrap(),
        exc_line: Regex::new(
            r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Interrupt|Exit|Iteration|Fault|Failure))(?::\s*(.*)|\s*)$",
        )
        .unwrap(),
        generic_colon_exc: Regex::new(r"^([A-Z][A-Za-z0-9_.]*):\s+(.+)$").unwrap(),
        engine_err: Regex::new(
            r"(?i)(?:\bERROR\b|\bCRITICAL\b|\bFAIL(?:ED)?\b|\[Error\]|molang|json.*error|particle.*error|syntaxerror)",
        )
        .unwrap(),
        leading_ts: Regex::new(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s*").unwrap(),
    })
}

pub fn parse_log_errors(
    source: &str,
    max_scan_bytes: u64,
    max_items: usize,
    log_file_override: Option<&Path>,
) -> Result<Value, String> {
    let log_path = match log_file_override {
        Some(p) => Some(p.to_path_buf()),
        None => find_latest_log(source)?,
    };
    let Some(log_path) = log_path.filter(|p| p.is_file()) else {
        return Ok(json!({
            "ok": false,
            "source": source,
            "error": format!("No log file found for source '{source}'"),
            "tracebacks": [],
            "errors": [],
        }));
    };

    let file_size = std::fs::metadata(&log_path)
        .map_err(|e| format!("Failed stat {}: {e}", log_path.display()))?
        .len();
    let mut f = File::open(&log_path)
        .map_err(|e| format!("Failed opening {}: {e}", log_path.display()))?;
    if file_size > max_scan_bytes {
        f.seek(SeekFrom::Start(file_size - max_scan_bytes))
            .map_err(|e| format!("Seek failed: {e}"))?;
    }
    let mut reader = BufReader::new(f);
    let mut raw_buf = Vec::new();
    if file_size > max_scan_bytes {
        let _ = reader.read_until(b'\n', &mut raw_buf);
    }

    let mut lines: Vec<String> = Vec::new();
    loop {
        raw_buf.clear();
        let n = reader
            .read_until(b'\n', &mut raw_buf)
            .map_err(|e| format!("Read failed: {e}"))?;
        if n == 0 {
            break;
        }
        lines.push(decode_log_line(&raw_buf));
    }

    let re = error_regexes();
    let mut tracebacks: Vec<Value> = Vec::new();
    let mut error_counts: HashMap<String, (usize, usize, usize)> = HashMap::new(); // sig -> (count, first_line, last_line)

    let mut i = 0usize;
    let n = lines.len();
    while i < n {
        let line = &lines[i];
        if re.tb_start.is_match(line) {
            let mut frames: Vec<Value> = Vec::new();
            let mut raw_block: Vec<String> = vec![line.clone()];
            let mut exc_type = "UnknownError".to_string();
            let mut exc_msg = String::new();
            let mut j = i + 1;
            while j < n && (j - i) < 80 {
                let ln = &lines[j];
                let body = re.leading_prefix.replace(ln, "");
                raw_block.push(ln.clone());
                if let Some(caps) = re.tb_frame.captures(&body) {
                    let file_s = caps.get(1).map(|m| m.as_str()).unwrap_or("");
                    let line_no: usize = caps
                        .get(2)
                        .and_then(|m| m.as_str().parse().ok())
                        .unwrap_or(0);
                    let func_s = caps
                        .get(3)
                        .map(|m| m.as_str().trim())
                        .unwrap_or("<module/syntax>");
                    frames.push(json!({
                        "file": file_s,
                        "line": line_no,
                        "function": func_s,
                    }));
                    j += 1;
                    continue;
                }
                let stripped = body.trim();
                if let Some(caps) = re.exc_line.captures(stripped) {
                    exc_type = caps.get(1).map(|m| m.as_str()).unwrap_or("UnknownError").to_string();
                    exc_msg = caps.get(2).map(|m| m.as_str().trim()).unwrap_or("").to_string();
                    j += 1;
                    break;
                }
                let is_caret = !stripped.is_empty() && stripped.chars().all(|c| c == '^' || c == '~');
                if body.starts_with(' ') || body.starts_with('\t') || stripped.is_empty() || is_caret {
                    j += 1;
                    continue;
                }
                if !frames.is_empty() {
                    if let Some(caps) = re.generic_colon_exc.captures(stripped) {
                        exc_type = caps.get(1).map(|m| m.as_str()).unwrap_or("UnknownError").to_string();
                        exc_msg = caps.get(2).map(|m| m.as_str().trim()).unwrap_or("").to_string();
                        j += 1;
                        break;
                    }
                }
                break;
            }
            let last_frame = frames.last().cloned().unwrap_or(Value::Null);
            let raw_tail_start = raw_block.len().saturating_sub(14);
            tracebacks.push(json!({
                "exception_type": exc_type,
                "message": exc_msg,
                "last_frame": last_frame,
                "frames": frames,
                "raw": raw_block[raw_tail_start..].join("\n"),
            }));
            i = j;
            continue;
        }

        if re.engine_err.is_match(line) {
            let norm = re.leading_ts.replace(line, "");
            let sig: String = norm.trim().chars().take(240).collect();
            error_counts
                .entry(sig)
                .and_modify(|e| {
                    e.0 += 1;
                    e.2 = i + 1;
                })
                .or_insert((1, i + 1, i + 1));
        }
        i += 1;
    }

    let mut dedup: Vec<(String, usize, usize, usize)> = error_counts
        .into_iter()
        .map(|(msg, (cnt, first_ln, last_ln))| (msg, cnt, first_ln, last_ln))
        .collect();
    dedup.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| b.3.cmp(&a.3)));
    let unique_count = dedup.len();
    let errors_json: Vec<Value> = dedup
        .into_iter()
        .take(max_items)
        .map(|(msg, cnt, first_ln, last_ln)| {
            json!({
                "message": msg,
                "count": cnt,
                "first_line_no": first_ln,
                "last_line_no": last_ln,
            })
        })
        .collect();

    let tb_total = tracebacks.len();
    let tb_slice_start = tb_total.saturating_sub(max_items);
    let tb_out: Vec<Value> = tracebacks.into_iter().skip(tb_slice_start).collect();

    Ok(json!({
        "ok": true,
        "source": source,
        "file": log_path.to_string_lossy(),
        "scanned_lines": n,
        "traceback_count": tb_total,
        "tracebacks": tb_out,
        "unique_error_count": unique_count,
        "errors": errors_json,
    }))
}
