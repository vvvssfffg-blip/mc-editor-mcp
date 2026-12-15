use std::collections::{HashSet, VecDeque};
use std::fs::File;
use std::io::{BufRead, BufReader, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use serde_json::{json, Value};
use walkdir::WalkDir;

use crate::util::{
    appdata_dir, decode_log_line, file_mtime_secs, get_default_editor_dir, get_default_work_root,
    glob_match, localappdata_dir, read_json_safe,
};

pub const REQUIRED_PLUGIN_FILES: &[&str] = &[
    "__init__.py",
    "PluginProperty.py",
    "Plugin.py",
    "server.py",
    "handlers.py",
    "model_auditor.py",
    "registry.py",
    "dispatcher.py",
    "bridge_state.py",
];

const TARGET_PROCESSES: &[&str] = &[
    "MCStudio.exe",
    "MC_Editor.exe",
    "Minecraft.Windows.Editor.exe",
    "Minecraft.Windows.exe",
];

#[cfg(windows)]
pub fn get_process_status() -> Value {
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
        TH32CS_SNAPPROCESS,
    };
    use windows_sys::Win32::System::Threading::{
        OpenProcess, QueryFullProcessImageNameW, PROCESS_QUERY_LIMITED_INFORMATION,
    };

    let targets_low: HashSet<String> = TARGET_PROCESSES.iter().map(|s| s.to_lowercase()).collect();
    let mut found: Vec<Value> = Vec::new();
    let mut running_names: HashSet<String> = HashSet::new();

    unsafe {
        let snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snap == INVALID_HANDLE_VALUE || snap.is_null() {
            return json!({"ok": false, "error": "CreateToolhelp32Snapshot failed", "processes": []});
        }
        let mut entry: PROCESSENTRY32W = std::mem::zeroed();
        entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
        if Process32FirstW(snap, &mut entry) != 0 {
            loop {
                let nul_pos = entry
                    .szExeFile
                    .iter()
                    .position(|&c| c == 0)
                    .unwrap_or(entry.szExeFile.len());
                let exe_name = String::from_utf16_lossy(&entry.szExeFile[..nul_pos]);
                if targets_low.contains(&exe_name.to_lowercase()) {
                    let pid = entry.th32ProcessID;
                    let mut full_path = String::new();
                    let h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
                    if !h.is_null() {
                        let mut buf = vec![0u16; 4096];
                        let mut len = buf.len() as u32;
                        if QueryFullProcessImageNameW(h, 0, buf.as_mut_ptr(), &mut len) != 0 {
                            full_path = String::from_utf16_lossy(&buf[..len as usize]);
                        }
                        CloseHandle(h);
                    }
                    // Normalize canonical casing matching TARGET_PROCESSES
                    let canonical = TARGET_PROCESSES
                        .iter()
                        .find(|t| t.eq_ignore_ascii_case(&exe_name))
                        .map(|s| s.to_string())
                        .unwrap_or(exe_name);
                    running_names.insert(canonical.clone());
                    found.push(json!({
                        "pid": pid,
                        "name": canonical,
                        "path": if full_path.is_empty() { Value::Null } else { Value::String(full_path) },
                    }));
                }
                if Process32NextW(snap, &mut entry) == 0 {
                    break;
                }
            }
        }
        CloseHandle(snap);
    }

    let mut checked: Vec<&str> = TARGET_PROCESSES.to_vec();
    checked.sort();
    json!({
        "ok": true,
        "mcstudio_running": running_names.contains("MCStudio.exe"),
        "editor_running": running_names.contains("MC_Editor.exe"),
        "editor_engine_running": running_names.contains("Minecraft.Windows.Editor.exe"),
        "modpc_game_running": running_names.contains("Minecraft.Windows.exe"),
        "processes": found,
        "checked_targets": checked,
    })
}

#[cfg(not(windows))]
pub fn get_process_status() -> Value {
    let mut checked: Vec<&str> = TARGET_PROCESSES.to_vec();
    checked.sort();
    json!({
        "ok": true,
        "mcstudio_running": false,
        "editor_running": false,
        "editor_engine_running": false,
        "modpc_game_running": false,
        "processes": [],
        "checked_targets": checked,
    })
}

pub fn find_latest_log(source: &str) -> Result<Option<PathBuf>, String> {
    let appdata = appdata_dir();
    let localappdata = localappdata_dir();

    if source == "edit_log" {
        let p = get_default_work_root().join("editor").join("edit.log");
        return Ok(if p.is_file() { Some(p) } else { None });
    }

    if source == "mcstudio" {
        let base = localappdata.join("Netease").join("MCStudio").join("log");
        if !base.is_dir() {
            return Ok(None);
        }
        let mut cands: Vec<PathBuf> = WalkDir::new(&base)
            .into_iter()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_type().is_file())
            .map(|e| e.into_path())
            .filter(|p| {
                p.extension()
                    .and_then(|s| s.to_str())
                    .map(|e| e.eq_ignore_ascii_case("log"))
                    .unwrap_or(false)
                    && !p
                        .components()
                        .any(|c| c.as_os_str().to_string_lossy().eq_ignore_ascii_case("errorlogs"))
            })
            .collect();
        cands.sort_by(|a, b| {
            file_mtime_secs(b)
                .partial_cmp(&file_mtime_secs(a))
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        return Ok(cands.into_iter().next());
    }

    let (base, pattern) = match source {
        "sunshine" => (appdata.join("Sunshine").join("Log"), "Sunshine.*.log"),
        "sunshine_game" => (appdata.join("Sunshine").join("Log"), "SunshineGame.*.log"),
        "editor_engine" => (
            get_default_editor_dir().join("Game").join("logs"),
            "Engine.*.log",
        ),
        "modpc_error" => (
            localappdata
                .join("Netease")
                .join("MCStudio")
                .join("log")
                .join("x64_mc")
                .join("errorlogs"),
            "*.log",
        ),
        _ => {
            return Err(format!(
                "Unknown log source '{source}'. Choose one of: edit_log, editor_engine, mcstudio, modpc_error, sunshine, sunshine_game"
            ));
        }
    };

    if !base.is_dir() {
        return Ok(None);
    }
    let mut cands: Vec<PathBuf> = std::fs::read_dir(&base)
        .map_err(|e| format!("Failed reading log dir {}: {e}", base.display()))?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| {
            p.is_file()
                && p.file_name()
                    .and_then(|s| s.to_str())
                    .map(|name| glob_match(pattern, name))
                    .unwrap_or(false)
        })
        .collect();
    cands.sort_by(|a, b| {
        file_mtime_secs(b)
            .partial_cmp(&file_mtime_secs(a))
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    Ok(cands.into_iter().next())
}

pub fn read_tail_lines(
    log_path: &Path,
    tail: usize,
    filter_text: Option<&str>,
    level: Option<&str>,
    max_scan_bytes: u64,
) -> Result<(Vec<String>, usize, bool), String> {
    let meta = std::fs::metadata(log_path)
        .map_err(|e| format!("Failed stat {}: {e}", log_path.display()))?;
    let file_size = meta.len();
    let truncated_head = file_size > max_scan_bytes;

    let mut f = File::open(log_path)
        .map_err(|e| format!("Failed opening {}: {e}", log_path.display()))?;
    if truncated_head {
        f.seek(SeekFrom::Start(file_size - max_scan_bytes))
            .map_err(|e| format!("Failed seeking {}: {e}", log_path.display()))?;
    }

    let mut reader = BufReader::new(f);
    let mut raw_buf = Vec::new();
    if truncated_head {
        // Discard partial first line
        let _ = reader.read_until(b'\n', &mut raw_buf);
        raw_buf.clear();
    }

    let lvl_up = level.map(|s| s.to_uppercase());
    let ft_low = filter_text.map(|s| s.to_lowercase());
    let mut ring: VecDeque<String> = VecDeque::with_capacity(tail.min(1024));
    let mut matched = 0usize;

    loop {
        raw_buf.clear();
        let n = reader
            .read_until(b'\n', &mut raw_buf)
            .map_err(|e| format!("Failed reading {}: {e}", log_path.display()))?;
        if n == 0 {
            break;
        }
        let line = decode_log_line(&raw_buf);
        if let Some(ref lu) = lvl_up {
            if !line.to_uppercase().contains(lu) {
                continue;
            }
        }
        if let Some(ref fl) = ft_low {
            if !line.to_lowercase().contains(fl) {
                continue;
            }
        }
        matched += 1;
        if ring.len() == tail {
            ring.pop_front();
        }
        ring.push_back(line);
    }

    Ok((ring.into_iter().collect(), matched, truncated_head))
}

pub fn read_logs(
    source: &str,
    tail: usize,
    filter_text: Option<&str>,
    level: Option<&str>,
) -> Result<Value, String> {
    let Some(log_path) = find_latest_log(source)? else {
        return Ok(json!({
            "ok": false,
            "source": source,
            "error": format!("No log files found for source '{source}'"),
            "lines": [],
        }));
    };
    let tail_clamped = tail.clamp(1, 1000);
    let (selected, matched, truncated_head) = read_tail_lines(
        &log_path,
        tail_clamped,
        filter_text.filter(|s| !s.is_empty()),
        level.filter(|s| !s.is_empty()),
        8 * 1024 * 1024,
    )?;
    let size = std::fs::metadata(&log_path).map(|m| m.len()).unwrap_or(0);
    Ok(json!({
        "ok": true,
        "source": source,
        "file": log_path.to_string_lossy(),
        "file_size_bytes": size,
        "mtime": file_mtime_secs(&log_path),
        "scanned_tail_window_only": truncated_head,
        "matched_lines": matched,
        "returned_lines": selected.len(),
        "content": selected.join("\n"),
    }))
}

pub fn check_plugin_installation(editor_dir: Option<&Path>) -> Value {
    let ed = editor_dir
        .map(PathBuf::from)
        .unwrap_or_else(get_default_editor_dir);
    let plugin_dir = ed.join("ExtPlugins").join("MC_MCP_Bridge");
    let stale_core_dir = ed.join("Plugins").join("MC_MCP_Bridge");
    let app_json_path = localappdata_dir()
        .join("Netease")
        .join("MCEditor")
        .join("app.json");

    let missing: Vec<&str> = REQUIRED_PLUGIN_FILES
        .iter()
        .copied()
        .filter(|name| !plugin_dir.join(name).is_file())
        .collect();

    let mut auto_load_enabled = false;
    if let Some(app_data) = read_json_safe(&app_json_path) {
        if let Some(ext_list) = app_data.get("ExtPlugins").and_then(|v| v.as_array()) {
            auto_load_enabled = ext_list
                .iter()
                .any(|x| x.as_str() == Some("MC_MCP_Bridge"));
        }
    }

    json!({
        "editor_dir": ed.to_string_lossy(),
        "editor_exe_exists": ed.join("MC_Editor.exe").is_file(),
        "plugin_dir": plugin_dir.to_string_lossy(),
        "installed": missing.is_empty(),
        "missing_files": missing,
        "auto_load_enabled": auto_load_enabled,
        "app_json": app_json_path.to_string_lossy(),
        "stale_plugins_dir_present": stale_core_dir.exists(),
    })
}

pub fn launch_editor_for_project(
    project_dir: &Path,
    editor_dir: Option<&Path>,
    replace_existing: bool,
) -> Result<Value, String> {
    let ed = editor_dir
        .map(PathBuf::from)
        .unwrap_or_else(get_default_editor_dir);
    let exe = ed.join("MC_Editor.exe");
    if !exe.is_file() {
        return Err(format!("MC_Editor.exe not found at {}", exe.display()));
    }

    let studio_json = project_dir.join("studio.json");
    let mut target_work_id = project_dir
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default();
    let mut target_work_name = target_work_id.clone();
    if let Some(sj) = read_json_safe(&studio_json) {
        if let Some(id) = sj.get("Id").and_then(|v| v.as_str()) {
            if !id.is_empty() {
                target_work_id = id.to_string();
            }
        }
        if let Some(nm) = sj.get("EditName").and_then(|v| v.as_str()) {
            if !nm.is_empty() {
                target_work_name = nm.to_string();
            }
        }
    }

    // NetEase MC_Editor.exe strictly forbids multiple instances (不允许多开).
    let proc_st = get_process_status();
    let editor_pids: Vec<u64> = proc_st
        .get("processes")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter(|p| p.get("name").and_then(|n| n.as_str()) == Some("MC_Editor.exe"))
                .filter_map(|p| p.get("pid").and_then(|n| n.as_u64()))
                .collect()
        })
        .unwrap_or_default();

    if !editor_pids.is_empty() {
        let running_pid = editor_pids[0];
        let bridge = crate::bridge_client::EditorBridgeClient::new(None);
        let mut running_work_id: Option<String> = None;
        let mut running_work_name: Option<String> = None;
        let mut running_port: Option<u16> = None;
        for inst in bridge.list_instances(false) {
            let ipid = inst.get("pid").and_then(|v| v.as_u64()).unwrap_or(0);
            if ipid == running_pid || running_work_id.is_none() {
                running_work_id = inst.get("work_id").and_then(|v| v.as_str()).map(|s| s.to_string());
                running_work_name = inst.get("work_name").and_then(|v| v.as_str()).map(|s| s.to_string());
                running_port = inst.get("port").and_then(|v| v.as_u64()).map(|p| p as u16);
            }
        }

        let same_proj = running_work_id.as_deref() == Some(target_work_id.as_str());
        if same_proj {
            return Ok(json!({
                "ok": true,
                "already_running": true,
                "same_project": true,
                "pid": running_pid,
                "work_id": running_work_id,
                "work_name": running_work_name,
                "port": running_port,
                "note": "MC_Editor.exe is already running for this project.",
            }));
        }
        if !replace_existing {
            return Ok(json!({
                "ok": false,
                "already_running": true,
                "same_project": false,
                "running_pid": running_pid,
                "running_work_id": running_work_id,
                "running_work_name": running_work_name,
                "target_work_id": target_work_id,
                "target_work_name": target_work_name,
                "error": format!(
                    "MC_Editor.exe does not allow multiple instances (不允许多开). Another project is currently open (pid={running_pid}, work_id={running_work_id:?}, work_name={running_work_name:?}). Close it first or call studio_launch_editor with replace_existing=true."
                ),
            }));
        }

        // replace_existing=true: save via bridge (best-effort), then close existing MC_Editor.exe
        if let Some(port) = running_port {
            let _ = bridge.call("save_project", json!({}), Some(port), None, 5.0, "auto");
        }
        for pid in &editor_pids {
            let _ = Command::new("taskkill")
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
        }
        for _ in 0..20 {
            std::thread::sleep(std::time::Duration::from_millis(250));
            if !get_process_status()
                .get("editor_running")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            {
                break;
            }
        }
    }

    let mut cmd_vec = vec![exe.to_string_lossy().into_owned()];
    let mut cmd = Command::new(&exe);
    cmd.current_dir(&ed)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    if studio_json.is_file() {
        cmd.arg(&studio_json);
        cmd_vec.push(studio_json.to_string_lossy().into_owned());
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const DETACHED_PROCESS: u32 = 0x00000008;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x00000200;
        cmd.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
    }

    let child = cmd
        .spawn()
        .map_err(|e| format!("Failed launching MC_Editor.exe: {e}"))?;

    Ok(json!({
        "ok": true,
        "pid": child.id(),
        "command": cmd_vec,
        "note": "MC_Editor.exe started. Wait ~8-15 seconds for Sunshine plugins & MC_MCP_Bridge to register, then call editor_status.",
    }))
}
