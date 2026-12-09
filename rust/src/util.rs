use std::env;
use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};

use encoding_rs::GB18030;
use serde_json::{Map, Number, Value};
use sha2::{Digest, Sha256};

pub const DEFAULT_WORK_ROOT_STR: &str = r"E:\MCStudioDownload\work";
pub const DEFAULT_EDITOR_DIR_STR: &str = r"E:\MCStudioDownload\MCX64Editor";
pub const DEFAULT_STUDIO_DIR_STR: &str = r"E:\MC\MCStudio";
pub const DEFAULT_GAME_CONFIG_ROOT_STR: &str = r"E:\MCStudioDownload\game\config";

pub fn home_dir() -> PathBuf {
    if let Ok(v) = env::var("USERPROFILE") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    if let Ok(v) = env::var("HOME") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    PathBuf::from(".")
}

pub fn appdata_dir() -> PathBuf {
    if let Ok(v) = env::var("APPDATA") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    home_dir().join("AppData").join("Roaming")
}

pub fn localappdata_dir() -> PathBuf {
    if let Ok(v) = env::var("LOCALAPPDATA") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    home_dir().join("AppData").join("Local")
}

fn detect_mcstudio_download_subdir(subdir: &str, marker_file: Option<&str>, fallback: &str) -> PathBuf {
    let check = |p: &Path| -> bool {
        if let Some(m) = marker_file {
            p.join(m).is_file()
        } else {
            p.is_dir()
        }
    };
    let fb = PathBuf::from(fallback);
    if check(&fb) {
        return fb;
    }
    for drive in b'C'..=b'Z' {
        let cand = PathBuf::from(format!(r"{}:\MCStudioDownload\{}", drive as char, subdir));
        if check(&cand) {
            return cand;
        }
    }
    fb
}

pub fn get_default_work_root() -> PathBuf {
    env::var("MCSTUDIO_WORK_ROOT")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| detect_mcstudio_download_subdir("work", None, DEFAULT_WORK_ROOT_STR))
}

pub fn get_default_editor_dir() -> PathBuf {
    env::var("MCSTUDIO_EDITOR_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            detect_mcstudio_download_subdir("MCX64Editor", Some("MC_Editor.exe"), DEFAULT_EDITOR_DIR_STR)
        })
}

#[allow(dead_code)]
pub fn get_default_studio_dir() -> PathBuf {
    env::var("MCSTUDIO_INSTALL_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(DEFAULT_STUDIO_DIR_STR))
}

pub fn get_default_game_config_root() -> PathBuf {
    env::var("MCSTUDIO_GAME_CONFIG_ROOT")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            detect_mcstudio_download_subdir(r"game\config", None, DEFAULT_GAME_CONFIG_ROOT_STR)
        })
}

pub fn get_state_root() -> PathBuf {
    if let Ok(override_dir) = env::var("MC_EDITOR_MCP_STATE_DIR") {
        if !override_dir.is_empty() {
            let p = PathBuf::from(override_dir);
            return std::fs::canonicalize(&p).unwrap_or(p);
        }
    }
    home_dir().join(".mc-editor-mcp")
}

pub fn get_bridge_dir() -> PathBuf {
    let d = get_state_root().join("bridge");
    let _ = std::fs::create_dir_all(&d);
    d
}

pub fn json_f64(v: f64) -> Value {
    if v.is_nan() {
        Value::String("NaN".to_string())
    } else if v.is_infinite() {
        Value::String(if v.is_sign_positive() {
            "Infinity".to_string()
        } else {
            "-Infinity".to_string()
        })
    } else {
        Number::from_f64(v)
            .map(Value::Number)
            .unwrap_or(Value::Null)
    }
}

pub fn to_json_pretty(val: &Value) -> String {
    serde_json::to_string_pretty(val).unwrap_or_else(|e| {
        serde_json::json!({"ok": false, "error": format!("JSON serialization error: {e}")})
            .to_string()
    })
}

pub fn decode_log_line(raw: &[u8]) -> String {
    let trimmed = trim_crlf_bytes(raw);
    match std::str::from_utf8(trimmed) {
        Ok(s) => s.to_string(),
        Err(_) => {
            let (cow, _, _) = GB18030.decode(trimmed);
            cow.into_owned()
        }
    }
}

fn trim_crlf_bytes(mut b: &[u8]) -> &[u8] {
    while let Some(&last) = b.last() {
        if last == b'\n' || last == b'\r' {
            b = &b[..b.len() - 1];
        } else {
            break;
        }
    }
    b
}

/// Strip `//` line comments and `/* ... */` block comments outside string literals (JSONC).
pub fn strip_jsonc(text: &str) -> String {
    let bytes = text.as_bytes();
    let n = bytes.len();
    let mut out = Vec::with_capacity(n);
    let mut in_str = false;
    let mut esc = false;
    let mut i = 0;

    while i < n {
        let b = bytes[i];
        if in_str {
            out.push(b);
            if esc {
                esc = false;
            } else if b == b'\\' {
                esc = true;
            } else if b == b'"' {
                in_str = false;
            }
            i += 1;
        } else if b == b'"' {
            in_str = true;
            out.push(b);
            i += 1;
        } else if b == b'/' && i + 1 < n && bytes[i + 1] == b'/' {
            i += 2;
            while i < n && bytes[i] != b'\r' && bytes[i] != b'\n' {
                i += 1;
            }
        } else if b == b'/' && i + 1 < n && bytes[i + 1] == b'*' {
            i += 2;
            while i + 1 < n && !(bytes[i] == b'*' && bytes[i + 1] == b'/') {
                if bytes[i] == b'\r' || bytes[i] == b'\n' {
                    out.push(bytes[i]);
                }
                i += 1;
            }
            i = (i + 2).min(n);
        } else {
            out.push(b);
            i += 1;
        }
    }

    String::from_utf8_lossy(&out).into_owned()
}

pub fn read_text_utf8_sig(path: &Path) -> Result<String, String> {
    let raw = std::fs::read(path).map_err(|e| format!("Failed reading {}: {e}", path.display()))?;
    let slice = if raw.starts_with(&[0xEF, 0xBB, 0xBF]) {
        &raw[3..]
    } else {
        &raw[..]
    };
    Ok(String::from_utf8_lossy(slice).into_owned())
}

pub fn read_json_safe(path: &Path) -> Option<Value> {
    if !path.is_file() {
        return None;
    }
    let text = read_text_utf8_sig(path).ok()?;
    serde_json::from_str(&text).ok()
}

pub fn read_json_lenient(path: &Path) -> Option<Value> {
    if !path.is_file() {
        return None;
    }
    let text = read_text_utf8_sig(path).ok()?;
    serde_json::from_str(&text)
        .ok()
        .or_else(|| serde_json::from_str(&strip_jsonc(&text)).ok())
}

pub fn sha256_bytes(data: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(data);
    hex::encode(h.finalize())
}

pub fn sha256_file(path: &Path) -> Result<String, String> {
    let mut f = File::open(path).map_err(|e| format!("Failed opening {}: {e}", path.display()))?;
    let mut h = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = f
            .read(&mut buf)
            .map_err(|e| format!("Failed reading {}: {e}", path.display()))?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(hex::encode(h.finalize()))
}

pub fn path_to_posix(path: &Path) -> String {
    path.to_string_lossy().replace('\\', "/")
}

pub fn strip_win_verbatim(path: &Path) -> PathBuf {
    let s = path.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{rest}"))
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        PathBuf::from(rest)
    } else {
        path.to_path_buf()
    }
}

pub fn file_mtime_secs(path: &Path) -> f64 {
    std::fs::metadata(path)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn now_unix_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Simple wildcard matcher (`*` and `?`), case-insensitive on Windows.
pub fn glob_match(pattern: &str, text: &str) -> bool {
    if pattern == "*" || pattern.is_empty() {
        return true;
    }
    let pat: Vec<char> = if cfg!(windows) {
        pattern.to_lowercase().chars().collect()
    } else {
        pattern.chars().collect()
    };
    let txt: Vec<char> = if cfg!(windows) {
        text.to_lowercase().chars().collect()
    } else {
        text.chars().collect()
    };
    let (mut pi, mut ti) = (0usize, 0usize);
    let mut star_pi: Option<usize> = None;
    let mut star_ti = 0usize;

    while ti < txt.len() {
        if pi < pat.len() && (pat[pi] == '?' || pat[pi] == txt[ti]) {
            pi += 1;
            ti += 1;
        } else if pi < pat.len() && pat[pi] == '*' {
            star_pi = Some(pi);
            pi += 1;
            star_ti = ti;
        } else if let Some(sp) = star_pi {
            pi = sp + 1;
            star_ti += 1;
            ti = star_ti;
        } else {
            return false;
        }
    }
    while pi < pat.len() && pat[pi] == '*' {
        pi += 1;
    }
    pi == pat.len()
}

pub fn err_json(msg: impl Into<String>) -> Value {
    let mut m = Map::new();
    m.insert("ok".into(), Value::Bool(false));
    m.insert("error".into(), Value::String(msg.into()));
    Value::Object(m)
}
