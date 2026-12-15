use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io::{Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::OnceLock;

use regex::Regex;
use serde_json::{json, Map, Value};
use similar::TextDiff;
use walkdir::WalkDir;
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipArchive, ZipWriter};

use crate::util::{
    file_mtime_secs, get_default_work_root, glob_match, path_to_posix, read_json_safe,
    read_text_utf8_sig, sha256_bytes, strip_jsonc, strip_win_verbatim,
};

pub const EXCLUDED_PACK_DIRS: &[&str] = &[
    "__pycache__",
    ".git",
    ".svn",
    ".idea",
    ".vscode",
    ".mcs",
    "db",
];

pub const EXCLUDED_PACK_FILES: &[&str] = &[
    ".ds_store",
    "thumbs.db",
    "desktop.ini",
    "studio.json",
    "work.mcscfg",
    "level.dat",
    "level.dat_old",
    "levelname.txt",
    "world_icon.jpeg",
];

pub const EXCLUDED_PACK_EXTS: &[&str] = &[".pyc", ".pyo", ".bak", ".tmp", ".log", ".zip"];

pub const BINARY_FILE_EXTS: &[&str] = &[
    ".png", ".jpg", ".jpeg", ".tga", ".bmp", ".gif", ".webp", ".ico", ".ogg", ".wav", ".mp3",
    ".fsb", ".fbx", ".glb", ".gltf", ".blend", ".blend1", ".zip", ".7z", ".rar", ".mep",
    ".mcpack", ".mcaddon", ".mcworld", ".dat", ".ldb", ".exe", ".dll", ".pyd", ".pyc", ".pyo",
    ".pdb",
];

pub fn is_excluded_dir_name(name: &str) -> bool {
    let low = name.to_lowercase();
    EXCLUDED_PACK_DIRS.iter().any(|&d| d == low)
}

pub fn is_excluded_file_name(name: &str) -> bool {
    let low = name.to_lowercase();
    EXCLUDED_PACK_FILES.iter().any(|&f| f == low)
}

pub fn has_ext_in(path: &Path, exts: &[&str]) -> bool {
    let Some(ext) = path.extension().and_then(|s| s.to_str()) else {
        return false;
    };
    let dot_low = format!(".{}", ext.to_lowercase());
    exts.iter().any(|&e| e == dot_low)
}

#[cfg(windows)]
fn to_wide_null(s: &str) -> Vec<u16> {
    use std::os::windows::ffi::OsStrExt;
    std::ffi::OsStr::new(s)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect()
}

#[cfg(windows)]
pub fn is_windows_reparse_point(path: &Path) -> bool {
    use windows_sys::Win32::Storage::FileSystem::{
        GetFileAttributesW, FILE_ATTRIBUTE_REPARSE_POINT, INVALID_FILE_ATTRIBUTES,
    };
    let wide = to_wide_null(&path.to_string_lossy());
    let attrs = unsafe { GetFileAttributesW(wide.as_ptr()) };
    if attrs == INVALID_FILE_ATTRIBUTES {
        return false;
    }
    (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0
}

#[cfg(not(windows))]
pub fn is_windows_reparse_point(path: &Path) -> bool {
    std::fs::symlink_metadata(path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
}

#[cfg(windows)]
fn expand_short_path_without_resolving(abs_raw: &Path) -> String {
    use windows_sys::Win32::Storage::FileSystem::GetLongPathNameW;

    fn get_long(s: &str) -> Option<String> {
        let wide = to_wide_null(s);
        let mut buf = vec![0u16; 32768];
        let n = unsafe { GetLongPathNameW(wide.as_ptr(), buf.as_mut_ptr(), buf.len() as u32) };
        if n > 0 && (n as usize) < buf.len() {
            Some(String::from_utf16_lossy(&buf[..n as usize]))
        } else {
            None
        }
    }

    let s = abs_raw.to_string_lossy().into_owned();
    if let Some(long) = get_long(&s) {
        return long;
    }
    let mut tail_parts: Vec<std::ffi::OsString> = Vec::new();
    let mut cur = abs_raw.to_path_buf();
    while let Some(parent) = cur.parent() {
        if parent == cur {
            break;
        }
        if let Some(name) = cur.file_name() {
            tail_parts.push(name.to_os_string());
        }
        cur = parent.to_path_buf();
        if let Some(expanded) = get_long(&cur.to_string_lossy()) {
            let mut out = PathBuf::from(expanded);
            for part in tail_parts.into_iter().rev() {
                out.push(part);
            }
            return out.to_string_lossy().into_owned();
        }
    }
    s
}

#[cfg(not(windows))]
fn expand_short_path_without_resolving(abs_raw: &Path) -> String {
    abs_raw.to_string_lossy().into_owned()
}

/// Lexical absolute path normalization WITHOUT resolving symlinks or Windows Junctions.
pub fn lexical_abs_path(path: &Path) -> PathBuf {
    let joined = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join(path)
    };
    let mut out = PathBuf::new();
    for comp in joined.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

/// Block destructive access to protected MinecraftPE_Netease / MinecraftPE_Netease_Editor
/// Windows Junctions BEFORE calling canonicalize()!
pub fn assert_not_protected_mc_junction(raw_path: &Path) -> Result<(), String> {
    let abs_raw = lexical_abs_path(raw_path);
    let expanded = expand_short_path_without_resolving(&abs_raw);
    let norm_raw = abs_raw.to_string_lossy().replace('/', "\\").to_lowercase();
    let norm_exp = expanded.replace('/', "\\").to_lowercase();

    let is_netease = [&norm_raw, &norm_exp].iter().any(|n| {
        n.contains("minecraftpe_netease")
            && (n.contains("minecraftworlds") || n.contains("games\\com.netease"))
    });

    if is_netease {
        let check_paths = [abs_raw.clone(), PathBuf::from(&expanded)];
        for cp in &check_paths {
            let self_reparse = is_windows_reparse_point(cp);
            let ancestor_reparse = cp.ancestors().skip(1).any(|anc| {
                expand_short_path_without_resolving(anc)
                    .to_lowercase()
                    .contains("minecraftpe_netease")
                    && is_windows_reparse_point(anc)
            });
            if self_reparse || ancestor_reparse {
                return Err(format!(
                    "Refused operation on protected MCStudio Windows Junction path: {}. Edit source files directly in the MCStudio workspace directory instead.",
                    abs_raw.display()
                ));
            }
        }
    }
    Ok(())
}

pub fn canonical_clean(path: &Path) -> PathBuf {
    std::fs::canonicalize(path)
        .map(|p| strip_win_verbatim(&p))
        .unwrap_or_else(|_| lexical_abs_path(path))
}

pub fn safe_resolve_inside(root: &Path, rel_path: &str) -> Result<PathBuf, String> {
    assert_not_protected_mc_junction(root)?;
    let raw_joined = lexical_abs_path(root).join(rel_path);
    assert_not_protected_mc_junction(&raw_joined)?;

    let root_resolved = canonical_clean(root);
    let candidate_raw = lexical_abs_path(&root_resolved.join(rel_path));
    // Canonicalize deepest existing ancestor so non-existent new files still get verified safely
    let candidate = if candidate_raw.exists() {
        canonical_clean(&candidate_raw)
    } else {
        let mut tail: Vec<std::ffi::OsString> = Vec::new();
        let mut cur = candidate_raw.clone();
        while !cur.exists() {
            let Some(name) = cur.file_name() else {
                break;
            };
            tail.push(name.to_os_string());
            let Some(parent) = cur.parent() else {
                break;
            };
            cur = parent.to_path_buf();
        }
        let mut base = canonical_clean(&cur);
        for t in tail.into_iter().rev() {
            base.push(t);
        }
        base
    };

    // Case-insensitive prefix comparison on Windows
    let inside = if cfg!(windows) {
        let r = root_resolved.to_string_lossy().to_lowercase();
        let c = candidate.to_string_lossy().to_lowercase();
        c == r || c.starts_with(&format!("{r}\\")) || c.starts_with(&format!("{r}/"))
    } else {
        candidate.starts_with(&root_resolved)
    };

    if !inside {
        return Err(format!(
            "Path traversal blocked: '{rel_path}' resolves outside project root '{}'",
            root_resolved.display()
        ));
    }
    Ok(candidate)
}

#[derive(Debug, Clone, Default)]
pub struct PackDirs {
    pub behavior_packs: Vec<PathBuf>,
    pub resource_packs: Vec<PathBuf>,
}

fn classify_pack_dir(pack_dir: &Path, fallback_kind: Option<&str>) -> Option<&'static str> {
    let mf = if pack_dir.join("manifest.json").is_file() {
        Some(pack_dir.join("manifest.json"))
    } else if pack_dir.join("pack_manifest.json").is_file() {
        Some(pack_dir.join("pack_manifest.json"))
    } else {
        None
    };

    if let Some(mf_path) = mf {
        if let Some(data) = read_json_safe(&mf_path) {
            if let Some(modules) = data.get("modules").and_then(|v| v.as_array()) {
                for m in modules {
                    if let Some(mt) = m.get("type").and_then(|v| v.as_str()) {
                        let low = mt.to_lowercase();
                        if matches!(low.as_str(), "data" | "script" | "javascript" | "client_data") {
                            return Some("behavior");
                        }
                        if matches!(low.as_str(), "resources" | "skin_pack" | "world_template") {
                            return Some("resource");
                        }
                    }
                }
            }
        }
    }

    if let Some(fb) = fallback_kind {
        return match fb {
            "behavior" => Some("behavior"),
            "resource" => Some("resource"),
            _ => None,
        };
    }

    let low_name = pack_dir
        .file_name()
        .map(|s| s.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    if low_name.starts_with("behavior_pack") {
        return Some("behavior");
    }
    if low_name.starts_with("resource_pack") {
        return Some("resource");
    }
    None
}

pub fn find_pack_dirs(project_dir: &Path) -> PackDirs {
    let mut out = PackDirs::default();
    if !project_dir.is_dir() {
        return out;
    }

    let mut add = |kind: Option<&str>, p: PathBuf| match kind {
        Some("behavior") => {
            if !out.behavior_packs.contains(&p) {
                out.behavior_packs.push(p);
            }
        }
        Some("resource") => {
            if !out.resource_packs.contains(&p) {
                out.resource_packs.push(p);
            }
        }
        _ => {}
    };

    // 1. Direct children (AddOn layout)
    if let Ok(rd) = std::fs::read_dir(project_dir) {
        let mut children: Vec<PathBuf> = rd.filter_map(|e| e.ok()).map(|e| e.path()).collect();
        children.sort();
        for child in children {
            if !child.is_dir() {
                continue;
            }
            let low = child
                .file_name()
                .map(|s| s.to_string_lossy().to_lowercase())
                .unwrap_or_default();
            if matches!(
                low.as_str(),
                "behavior_packs" | "resource_packs" | "db" | ".mcs" | "__pycache__"
            ) {
                continue;
            }
            let has_mf =
                child.join("manifest.json").is_file() || child.join("pack_manifest.json").is_file();
            if has_mf || low.starts_with("behavior_pack") || low.starts_with("resource_pack") {
                add(classify_pack_dir(&child, None), child);
            }
        }
    }

    // 2. Map nested directories
    for (folder, fb) in [("behavior_packs", "behavior"), ("resource_packs", "resource")] {
        let parent = project_dir.join(folder);
        if parent.is_dir() {
            if let Ok(rd) = std::fs::read_dir(&parent) {
                let mut children: Vec<PathBuf> =
                    rd.filter_map(|e| e.ok()).map(|e| e.path()).collect();
                children.sort();
                for child in children {
                    if !child.is_dir() {
                        continue;
                    }
                    let name = child
                        .file_name()
                        .map(|s| s.to_string_lossy().into_owned())
                        .unwrap_or_default();
                    if is_excluded_dir_name(&name) {
                        continue;
                    }
                    add(classify_pack_dir(&child, Some(fb)), child);
                }
            }
        }
    }

    out
}

pub fn manifest_summary(pack_dir: &Path) -> Value {
    let mf_path = if pack_dir.join("manifest.json").is_file() {
        pack_dir.join("manifest.json")
    } else {
        pack_dir.join("pack_manifest.json")
    };
    let data = read_json_safe(&mf_path);
    let header = data
        .as_ref()
        .and_then(|d| d.get("header"))
        .and_then(|v| v.as_object());
    let mod_vers: Vec<Value> = data
        .as_ref()
        .and_then(|d| d.get("modules"))
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|m| m.as_object().map(|o| o.get("version").cloned().unwrap_or(Value::Null)))
                .collect()
        })
        .unwrap_or_default();
    let deps: Vec<Value> = data
        .as_ref()
        .and_then(|d| d.get("dependencies"))
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|d| {
                    d.as_object().map(|o| {
                        json!({
                            "uuid": o.get("uuid").cloned().unwrap_or(Value::Null),
                            "version": o.get("version").cloned().unwrap_or(Value::Null),
                        })
                    })
                })
                .collect()
        })
        .unwrap_or_default();

    json!({
        "name": pack_dir.file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default(),
        "path": pack_dir.to_string_lossy(),
        "manifest_file": if mf_path.is_file() { Value::String(mf_path.to_string_lossy().into_owned()) } else { Value::Null },
        "uuid": header.and_then(|h| h.get("uuid")).cloned().unwrap_or(Value::Null),
        "version": header.and_then(|h| h.get("version")).cloned().unwrap_or(Value::Null),
        "module_versions": mod_vers,
        "dependencies": deps,
    })
}

pub fn list_studio_projects(work_root: Option<&Path>, kind: &str) -> Vec<Value> {
    let root = work_root
        .map(PathBuf::from)
        .unwrap_or_else(get_default_work_root);
    if !root.is_dir() {
        return Vec::new();
    }

    let kind_low = kind.to_lowercase();
    let mut projects: Vec<(f64, Value)> = Vec::new();

    let Ok(accounts) = std::fs::read_dir(&root) else {
        return Vec::new();
    };
    let mut acc_dirs: Vec<PathBuf> = accounts.filter_map(|e| e.ok()).map(|e| e.path()).collect();
    acc_dirs.sort();

    for acc_dir in acc_dirs {
        if !acc_dir.is_dir() {
            continue;
        }
        let acc_name = acc_dir
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        if acc_name.eq_ignore_ascii_case("editor") || acc_name.starts_with('.') {
            continue;
        }
        let cpp_dir = acc_dir.join("Cpp");
        if !cpp_dir.is_dir() {
            continue;
        }
        for ptype in ["AddOn", "Map"] {
            if kind_low != "all" && kind_low != ptype.to_lowercase() {
                continue;
            }
            let type_dir = cpp_dir.join(ptype);
            if !type_dir.is_dir() {
                continue;
            }
            let Ok(entries) = std::fs::read_dir(&type_dir) else {
                continue;
            };
            let mut proj_dirs: Vec<PathBuf> =
                entries.filter_map(|e| e.ok()).map(|e| e.path()).collect();
            proj_dirs.sort();
            for proj_dir in proj_dirs {
                if !proj_dir.is_dir() {
                    continue;
                }
                let studio_json = read_json_safe(&proj_dir.join("studio.json"));
                let mcscfg = read_json_safe(&proj_dir.join("work.mcscfg"));
                let packs = find_pack_dirs(&proj_dir);
                if studio_json.is_none()
                    && mcscfg.is_none()
                    && packs.behavior_packs.is_empty()
                    && packs.resource_packs.is_empty()
                {
                    continue;
                }

                let work_id = proj_dir
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_default();
                let name = mcscfg
                    .as_ref()
                    .and_then(|v| v.get("Name"))
                    .and_then(|v| v.as_str())
                    .or_else(|| {
                        studio_json
                            .as_ref()
                            .and_then(|v| v.get("EditName"))
                            .and_then(|v| v.as_str())
                    })
                    .unwrap_or(&work_id)
                    .to_string();

                let mtime = file_mtime_secs(&proj_dir);
                let val = json!({
                    "account": acc_name,
                    "type": ptype,
                    "work_id": work_id,
                    "name": name,
                    "path": proj_dir.to_string_lossy(),
                    "namespace": studio_json.as_ref().and_then(|v| v.get("NameSpace")).cloned().unwrap_or(Value::Null),
                    "edit_version": studio_json.as_ref().and_then(|v| v.get("EditVersion")).cloned().unwrap_or(Value::Null),
                    "update_time": mcscfg.as_ref().and_then(|v| v.get("UpdateTime")).cloned().unwrap_or(Value::Null),
                    "mtime": mtime,
                    "behavior_packs": packs.behavior_packs.iter().map(|p| manifest_summary(p)).collect::<Vec<_>>(),
                    "resource_packs": packs.resource_packs.iter().map(|p| manifest_summary(p)).collect::<Vec<_>>(),
                });
                projects.push((mtime, val));
            }
        }
    }

    projects.sort_by(|a, b| {
        b.0.partial_cmp(&a.0)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    projects.into_iter().map(|(_, v)| v).collect()
}

pub fn resolve_project(project_ref: &str, work_root: Option<&Path>) -> Result<PathBuf, String> {
    let candidate = Path::new(project_ref);
    if candidate.is_dir() {
        assert_not_protected_mc_junction(candidate)?;
        return Ok(canonical_clean(candidate));
    }

    let all = list_studio_projects(work_root, "all");
    for p in &all {
        if p.get("work_id").and_then(|v| v.as_str()) == Some(project_ref) {
            if let Some(ps) = p.get("path").and_then(|v| v.as_str()) {
                return Ok(canonical_clean(Path::new(ps)));
            }
        }
    }
    for p in &all {
        if p.get("name").and_then(|v| v.as_str()) == Some(project_ref) {
            if let Some(ps) = p.get("path").and_then(|v| v.as_str()) {
                return Ok(canonical_clean(Path::new(ps)));
            }
        }
    }
    let ref_low = project_ref.to_lowercase();
    let matches: Vec<&Value> = all
        .iter()
        .filter(|p| {
            p.get("name")
                .and_then(|v| v.as_str())
                .map(|s| s.to_lowercase().contains(&ref_low))
                .unwrap_or(false)
        })
        .collect();

    if matches.len() == 1 {
        if let Some(ps) = matches[0].get("path").and_then(|v| v.as_str()) {
            return Ok(canonical_clean(Path::new(ps)));
        }
    }
    if matches.len() > 1 {
        let names: Vec<String> = matches
            .iter()
            .take(5)
            .map(|m| {
                format!(
                    "{} ({})",
                    m.get("name").and_then(|v| v.as_str()).unwrap_or(""),
                    m.get("work_id").and_then(|v| v.as_str()).unwrap_or("")
                )
            })
            .collect();
        return Err(format!(
            "Ambiguous project '{project_ref}', matches: {}",
            names.join(", ")
        ));
    }

    Err(format!("MCStudio project not found: '{project_ref}'"))
}

pub fn get_project_details(project_dir: &Path) -> Value {
    let studio_json = read_json_safe(&project_dir.join("studio.json"));
    let mcscfg = read_json_safe(&project_dir.join("work.mcscfg"));
    let packs = find_pack_dirs(project_dir);

    let count_assets = |pack_dirs: &[PathBuf]| -> Map<String, Value> {
        let mut counts: HashMap<String, usize> = HashMap::new();
        for pd in pack_dirs {
            for entry in WalkDir::new(pd).into_iter().filter_map(|e| e.ok()) {
                if !entry.file_type().is_file() {
                    continue;
                }
                let Ok(rel) = entry.path().strip_prefix(pd) else {
                    continue;
                };
                if rel
                    .components()
                    .any(|c| is_excluded_dir_name(&c.as_os_str().to_string_lossy()))
                {
                    continue;
                }
                let parts: Vec<String> = rel
                    .components()
                    .map(|c| c.as_os_str().to_string_lossy().into_owned())
                    .collect();
                let top = if parts.len() > 1 {
                    parts[0].clone()
                } else {
                    "_root".to_string()
                };
                *counts.entry(top).or_insert(0) += 1;
            }
        }
        let mut m = Map::new();
        for (k, v) in counts {
            m.insert(k, Value::from(v));
        }
        m
    };

    let work_id = project_dir
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default();
    let name = mcscfg
        .as_ref()
        .and_then(|v| v.get("Name"))
        .and_then(|v| v.as_str())
        .or_else(|| {
            studio_json
                .as_ref()
                .and_then(|v| v.get("EditName"))
                .and_then(|v| v.as_str())
        })
        .unwrap_or(&work_id)
        .to_string();

    json!({
        "work_id": work_id,
        "path": project_dir.to_string_lossy(),
        "name": name,
        "namespace": studio_json.as_ref().and_then(|v| v.get("NameSpace")).cloned().unwrap_or(Value::Null),
        "is_map": project_dir.join("level.dat").is_file() || project_dir.join("db").is_dir(),
        "has_studio_json": project_dir.join("studio.json").is_file(),
        "has_work_mcscfg": project_dir.join("work.mcscfg").is_file(),
        "behavior_packs": packs.behavior_packs.iter().map(|p| manifest_summary(p)).collect::<Vec<_>>(),
        "resource_packs": packs.resource_packs.iter().map(|p| manifest_summary(p)).collect::<Vec<_>>(),
        "behavior_asset_counts": Value::Object(count_assets(&packs.behavior_packs)),
        "resource_asset_counts": Value::Object(count_assets(&packs.resource_packs)),
        "world_behavior_packs": read_json_safe(&project_dir.join("world_behavior_packs.json")).unwrap_or(Value::Null),
        "world_resource_packs": read_json_safe(&project_dir.join("world_resource_packs.json")).unwrap_or(Value::Null),
    })
}

pub fn list_pack_files(
    project_dir: &Path,
    pack_kind: &str,
    subpath: &str,
    pattern: &str,
    limit: usize,
) -> Result<Vec<Value>, String> {
    let packs = find_pack_dirs(project_dir);
    let mut roots: Vec<(&str, PathBuf)> = Vec::new();
    if pack_kind == "all" || pack_kind == "behavior" {
        for p in packs.behavior_packs {
            roots.push(("behavior", p));
        }
    }
    if pack_kind == "all" || pack_kind == "resource" {
        for p in packs.resource_packs {
            roots.push(("resource", p));
        }
    }

    let proj_clean = canonical_clean(project_dir);
    let mut results: Vec<Value> = Vec::new();
    for (kind, pack_dir) in roots {
        let scan_root = if !subpath.is_empty() {
            safe_resolve_inside(&pack_dir, subpath)?
        } else {
            pack_dir.clone()
        };
        if !scan_root.is_dir() {
            continue;
        }
        let pack_clean = canonical_clean(&pack_dir);
        let mut files: Vec<PathBuf> = WalkDir::new(&scan_root)
            .into_iter()
            .filter_entry(|e| {
                if e.depth() == 0 {
                    return true;
                }
                if e.file_type().is_dir() {
                    let name = e.file_name().to_string_lossy();
                    return !is_excluded_dir_name(&name);
                }
                true
            })
            .filter_map(|e| e.ok())
            .filter(|e| e.file_type().is_file())
            .map(|e| e.into_path())
            .collect();
        files.sort();

        for f in files {
            let fname = f
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default();
            if is_excluded_file_name(&fname) || has_ext_in(&f, EXCLUDED_PACK_EXTS) {
                continue;
            }
            if !glob_match(pattern, &fname) {
                continue;
            }
            let f_clean = canonical_clean(&f);
            let rel_pack = f_clean
                .strip_prefix(&pack_clean)
                .map(path_to_posix)
                .unwrap_or_else(|_| fname.clone());
            let rel_proj = f_clean
                .strip_prefix(&proj_clean)
                .map(path_to_posix)
                .unwrap_or_else(|_| rel_pack.clone());
            let size = std::fs::metadata(&f).map(|m| m.len()).unwrap_or(0);
            results.push(json!({
                "pack_kind": kind,
                "pack_name": pack_dir.file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default(),
                "project_rel_path": rel_proj,
                "pack_rel_path": rel_pack,
                "size": size,
            }));
            if results.len() >= limit {
                return Ok(results);
            }
        }
    }
    Ok(results)
}

pub fn read_pack_file(project_dir: &Path, rel_path: &str, max_chars: usize) -> Result<Value, String> {
    let target = safe_resolve_inside(project_dir, rel_path)?;
    if !target.is_file() {
        return Err(format!("File not found: {rel_path}"));
    }
    let raw = std::fs::read(&target)
        .map_err(|e| format!("Failed reading {}: {e}", target.display()))?;
    let proj_clean = canonical_clean(project_dir);
    let rel_proj = target
        .strip_prefix(&proj_clean)
        .map(path_to_posix)
        .unwrap_or_else(|_| rel_path.replace('\\', "/"));

    let sample = &raw[..raw.len().min(8192)];
    let is_binary = has_ext_in(&target, BINARY_FILE_EXTS) || sample.contains(&0u8);
    if is_binary {
        let ext = target
            .extension()
            .and_then(|s| s.to_str())
            .map(|e| format!(".{e}"))
            .unwrap_or_else(|| "unknown".into());
        return Ok(json!({
            "path": target.to_string_lossy(),
            "project_rel_path": rel_proj,
            "size_bytes": raw.len(),
            "is_binary": true,
            "sha256": sha256_bytes(&raw),
            "content": Value::Null,
            "note": format!("Binary file ({ext}) skipped text decoding."),
        }));
    }

    let text = String::from_utf8_lossy(&raw).into_owned();
    let char_count = text.chars().count();
    let truncated = char_count > max_chars;
    let content: String = if truncated {
        text.chars().take(max_chars).collect()
    } else {
        text
    };
    Ok(json!({
        "path": target.to_string_lossy(),
        "project_rel_path": rel_proj,
        "size_bytes": raw.len(),
        "is_binary": false,
        "truncated": truncated,
        "content": content,
    }))
}

pub fn write_pack_file(
    project_dir: &Path,
    rel_path: &str,
    content: &str,
    create_parents: bool,
) -> Result<Value, String> {
    assert_not_protected_mc_junction(project_dir)?;
    let target = safe_resolve_inside(project_dir, rel_path)?;
    if create_parents {
        if let Some(parent) = target.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("Failed creating parent dir {}: {e}", parent.display()))?;
        }
    }
    let raw = content.as_bytes();
    std::fs::write(&target, raw)
        .map_err(|e| format!("Failed writing {}: {e}", target.display()))?;
    let proj_clean = canonical_clean(project_dir);
    let rel_proj = target
        .strip_prefix(&proj_clean)
        .map(path_to_posix)
        .unwrap_or_else(|_| rel_path.replace('\\', "/"));
    Ok(json!({
        "ok": true,
        "path": target.to_string_lossy(),
        "project_rel_path": rel_proj,
        "size_bytes": raw.len(),
    }))
}

#[derive(Debug, Clone)]
pub struct PatchEdit {
    pub target: String,
    pub replacement: String,
    pub replace_all: bool,
}

pub fn patch_pack_file(
    project_dir: &Path,
    rel_path: &str,
    edits: &[PatchEdit],
    dry_run: bool,
    expected_sha256: Option<&str>,
) -> Result<Value, String> {
    assert_not_protected_mc_junction(project_dir)?;
    let target = safe_resolve_inside(project_dir, rel_path)?;
    if !target.is_file() {
        return Err(format!("File not found: {rel_path}"));
    }
    let raw = std::fs::read(&target)
        .map_err(|e| format!("Failed reading {}: {e}", target.display()))?;
    if has_ext_in(&target, BINARY_FILE_EXTS) || raw[..raw.len().min(8192)].contains(&0u8) {
        return Err(format!("Cannot text-patch binary file: {rel_path}"));
    }
    if edits.is_empty() {
        return Err("edits must be a non-empty list of {target, replacement} objects".into());
    }

    let actual_sha = sha256_bytes(&raw);
    if let Some(exp) = expected_sha256 {
        if actual_sha != exp {
            return Err(format!(
                "File '{rel_path}' changed concurrently during patch (sha256 mismatch); please retry."
            ));
        }
    }

    let has_bom = raw.starts_with(&[0xEF, 0xBB, 0xBF]);
    let body_bytes = if has_bom { &raw[3..] } else { &raw[..] };
    let original_raw = std::str::from_utf8(body_bytes).map_err(|e| {
        format!(
            "File '{rel_path}' is not valid UTF-8 ({e}); refusing to text-patch to avoid corrupting non-UTF-8 text."
        )
    })?;

    let uses_crlf = original_raw.contains("\r\n");
    let original = original_raw.replace("\r\n", "\n");

    let mut spans: Vec<(usize, usize, String, usize)> = Vec::new();
    let mut applied_counts: Vec<usize> = Vec::new();

    for (idx, edit) in edits.iter().enumerate() {
        let old_s = edit.target.replace("\r\n", "\n");
        let new_s = edit.replacement.replace("\r\n", "\n");
        if old_s.is_empty() {
            return Err(format!("Edit entry {idx} has empty 'target'"));
        }

        let mut occurrences: Vec<usize> = Vec::new();
        let mut pos = 0usize;
        while let Some(found) = original[pos..].find(&old_s) {
            let abs_pos = pos + found;
            occurrences.push(abs_pos);
            pos = abs_pos + old_s.len();
        }
        if occurrences.is_empty() {
            return Err(format!("Edit entry {idx} target not found in '{rel_path}'"));
        }
        if occurrences.len() > 1 && !edit.replace_all {
            return Err(format!(
                "Edit entry {idx} matched {} occurrences in '{rel_path}'. Provide more surrounding context or set replace_all=True.",
                occurrences.len()
            ));
        }
        let chosen: Vec<usize> = if edit.replace_all {
            occurrences
        } else {
            vec![occurrences[0]]
        };
        applied_counts.push(chosen.len());
        for start in chosen {
            spans.push((start, start + old_s.len(), new_s.clone(), idx));
        }
    }

    spans.sort_by_key(|x| (x.0, x.1));
    for i in 1..spans.len() {
        if spans[i].0 < spans[i - 1].1 {
            return Err(format!(
                "Edit entries {} and {} overlap in '{rel_path}'; combine them into one edit.",
                spans[i - 1].3,
                spans[i].3
            ));
        }
    }

    let mut updated_lf = String::with_capacity(original.len());
    let mut cursor = 0usize;
    for (start, end, repl, _) in &spans {
        updated_lf.push_str(&original[cursor..*start]);
        updated_lf.push_str(repl);
        cursor = *end;
    }
    updated_lf.push_str(&original[cursor..]);

    let diff = TextDiff::from_lines(&original, &updated_lf);
    let diff_text = diff
        .unified_diff()
        .context_radius(2)
        .header(&format!("before/{rel_path}"), &format!("after/{rel_path}"))
        .to_string();

    if !dry_run {
        let disk_str = if uses_crlf {
            updated_lf.replace('\n', "\r\n")
        } else {
            updated_lf.clone()
        };
        let mut out_bytes = Vec::with_capacity(disk_str.len() + 3);
        if has_bom {
            out_bytes.extend_from_slice(&[0xEF, 0xBB, 0xBF]);
        }
        out_bytes.extend_from_slice(disk_str.as_bytes());
        std::fs::write(&target, &out_bytes)
            .map_err(|e| format!("Failed writing {}: {e}", target.display()))?;
    }

    let proj_clean = canonical_clean(project_dir);
    let rel_proj = target
        .strip_prefix(&proj_clean)
        .map(path_to_posix)
        .unwrap_or_else(|_| rel_path.replace('\\', "/"));

    Ok(json!({
        "ok": true,
        "dry_run": dry_run,
        "path": target.to_string_lossy(),
        "project_rel_path": rel_proj,
        "edits_applied": edits.len(),
        "replacements": applied_counts,
        "original_sha256": actual_sha,
        "new_content": updated_lf,
        "diff": diff_text,
    }))
}

fn ident_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[a-zA-Z_][a-zA-Z0-9_]*$").unwrap())
}

pub fn create_ui_screen_json(
    project_dir: &Path,
    screen_name: &str,
    namespace: Option<&str>,
    controls: Option<&Map<String, Value>>,
    is_hud: bool,
) -> Result<Value, String> {
    assert_not_protected_mc_junction(project_dir)?;
    if !ident_re().is_match(screen_name) {
        return Err(format!(
            "Invalid UI screen_name '{screen_name}'. Use ASCII identifier characters."
        ));
    }

    let packs = find_pack_dirs(project_dir);
    let Some(res_pack) = packs.resource_packs.first() else {
        return Err(format!(
            "No resource_pack found in project {}",
            project_dir.display()
        ));
    };
    let ui_dir = res_pack.join("ui");
    std::fs::create_dir_all(&ui_dir)
        .map_err(|e| format!("Failed creating ui dir {}: {e}", ui_dir.display()))?;

    let ns = namespace.filter(|s| !s.is_empty()).unwrap_or(screen_name);
    if !ident_re().is_match(ns) {
        return Err(format!(
            "Invalid UI namespace '{ns}'. Use ASCII identifier characters."
        ));
    }

    let mut root_controls_mount: Vec<Value> = Vec::new();
    let main_def = if is_hud {
        json!({
            "type": "panel",
            "size": ["100%", "100%"],
            "controls": [{ format!("root_panel@{ns}.root_panel"): {} }],
        })
    } else {
        json!({
            "type": "screen",
            "absorbs_input": true,
            "is_showing_menu": true,
            "should_steal_mouse": false,
            "render_game_behind": true,
            "render_only_when_topmost": true,
            "controls": [{ format!("root_panel@{ns}.root_panel"): {} }],
        })
    };

    let mut screen_def = Map::new();
    screen_def.insert("namespace".into(), Value::String(ns.to_string()));
    screen_def.insert("main".into(), main_def);

    if let Some(ctrl_map) = controls {
        let mut referenced: HashSet<String> = HashSet::new();

        fn collect_refs(obj: &Value, ns: &str, out: &mut HashSet<String>) {
            match obj {
                Value::Object(map) => {
                    for (ck, cv) in map {
                        if let Some((_, ref_target)) = ck.split_once('@') {
                            if !ref_target.contains('.') {
                                out.insert(ref_target.to_string());
                            } else if let Some(rest) = ref_target.strip_prefix(&format!("{ns}.")) {
                                out.insert(rest.to_string());
                            }
                        }
                        collect_refs(cv, ns, out);
                    }
                }
                Value::Array(arr) => {
                    for item in arr {
                        collect_refs(item, ns, out);
                    }
                }
                _ => {}
            }
        }

        for (k, v) in ctrl_map {
            screen_def.insert(k.clone(), v.clone());
            if let Some((_, parent_ref)) = k.split_once('@') {
                if !parent_ref.contains('.') {
                    referenced.insert(parent_ref.to_string());
                } else if let Some(rest) = parent_ref.strip_prefix(&format!("{ns}.")) {
                    referenced.insert(rest.to_string());
                }
            }
            if let Some(c_arr) = v.as_object().and_then(|o| o.get("controls")) {
                collect_refs(c_arr, ns, &mut referenced);
            }
        }

        for (k, v) in ctrl_map {
            if matches!(k.as_str(), "namespace" | "main" | "root_panel") {
                continue;
            }
            let Some(v_obj) = v.as_object() else {
                continue;
            };
            let ctrl_key = k.split('@').next().unwrap_or(k);
            if referenced.contains(ctrl_key) {
                continue;
            }
            let has_unbound_var = v_obj.iter().any(|(pk, pv)| {
                !pk.starts_with('$')
                    && pv
                        .as_str()
                        .map(|s| {
                            s.starts_with('$')
                                && !v_obj.contains_key(&format!("{s}|default"))
                                && !v_obj.contains_key(s)
                        })
                        .unwrap_or(false)
            });
            if has_unbound_var {
                continue;
            }
            let mut m = Map::new();
            m.insert(format!("{ctrl_key}@{ns}.{ctrl_key}"), json!({}));
            root_controls_mount.push(Value::Object(m));
        }
    }

    if let Some(existing_rp) = screen_def.get_mut("root_panel").and_then(|v| v.as_object_mut()) {
        if !root_controls_mount.is_empty() {
            let arr = existing_rp
                .entry("controls")
                .or_insert_with(|| Value::Array(Vec::new()));
            if let Some(list) = arr.as_array_mut() {
                list.extend(root_controls_mount);
            }
        }
    } else {
        screen_def.insert(
            "root_panel".into(),
            json!({
                "type": "panel",
                "size": ["100%", "100%"],
                "anchor_from": "center",
                "anchor_to": "center",
                "controls": root_controls_mount,
            }),
        );
    }

    // Safely parse existing _ui_defs.json BEFORE writing
    let ui_defs_path = ui_dir.join("_ui_defs.json");
    let mut defs_data = if ui_defs_path.is_file() {
        let raw_defs = read_text_utf8_sig(&ui_defs_path)?;
        let parsed: Value = serde_json::from_str(&raw_defs)
            .or_else(|_| serde_json::from_str(&strip_jsonc(&raw_defs)))
            .map_err(|e| {
                format!(
                    "Existing '{}' contains invalid JSON ({e}). Refusing to overwrite it to prevent losing existing UI screen registrations.",
                    ui_defs_path.display()
                )
            })?;
        let Some(obj) = parsed.as_object() else {
            return Err(format!(
                "Existing '{}' has unexpected schema; expected object with 'ui_defs' list.",
                ui_defs_path.display()
            ));
        };
        if let Some(ud) = obj.get("ui_defs") {
            if !ud.is_array() {
                return Err(format!(
                    "Existing '{}' has unexpected schema; expected 'ui_defs' list.",
                    ui_defs_path.display()
                ));
            }
        }
        obj.clone()
    } else {
        let mut m = Map::new();
        m.insert("ui_defs".into(), Value::Array(Vec::new()));
        m
    };

    let ui_file = ui_dir.join(format!("{screen_name}.json"));
    let ui_text = serde_json::to_string_pretty(&Value::Object(screen_def))
        .map_err(|e| format!("JSON serialize error: {e}"))?
        + "\n";
    std::fs::write(&ui_file, ui_text.as_bytes())
        .map_err(|e| format!("Failed writing {}: {e}", ui_file.display()))?;

    let rel_entry = format!("ui/{screen_name}.json");
    let arr = defs_data
        .entry("ui_defs".to_string())
        .or_insert_with(|| Value::Array(Vec::new()));
    if let Some(list) = arr.as_array_mut() {
        if !list.iter().any(|x| x.as_str() == Some(&rel_entry)) {
            list.push(Value::String(rel_entry.clone()));
        }
    }
    let defs_text = serde_json::to_string_pretty(&Value::Object(defs_data))
        .map_err(|e| format!("JSON serialize error: {e}"))?
        + "\n";
    std::fs::write(&ui_defs_path, defs_text.as_bytes())
        .map_err(|e| format!("Failed writing {}: {e}", ui_defs_path.display()))?;

    Ok(json!({
        "ok": true,
        "ui_file": ui_file.to_string_lossy(),
        "ui_defs_file": ui_defs_path.to_string_lossy(),
        "ui_screen_def": format!("{ns}.main"),
        "root_type": if is_hud { "panel" } else { "screen" },
        "registered_entry": rel_entry,
    }))
}

pub fn parse_version_triplet(hv: Option<&Value>) -> Option<[u64; 3]> {
    let arr = hv?.as_array()?;
    if arr.len() != 3 {
        return None;
    }
    let mut out = [0u64; 3];
    for (i, item) in arr.iter().enumerate() {
        if item.is_boolean() {
            return None;
        }
        if let Some(n) = item.as_u64() {
            out[i] = n;
        } else if let Some(s) = item.as_str() {
            out[i] = s.trim().parse::<u64>().ok()?;
        } else {
            return None;
        }
    }
    Some(out)
}

fn increment_version(
    cur: [u64; 3],
    bump: &str,
    explicit: Option<[u64; 3]>,
) -> Result<[u64; 3], String> {
    if let Some(exp) = explicit {
        return Ok(exp);
    }
    match bump {
        "major" => Ok([cur[0] + 1, 0, 0]),
        "minor" => Ok([cur[0], cur[1] + 1, 0]),
        "patch" => Ok([cur[0], cur[1], cur[2] + 1]),
        _ => Err(format!(
            "Invalid bump '{bump}'. Expected 'major', 'minor', or 'patch'."
        )),
    }
}

pub fn sync_world_pack_versions_in_dir(
    target_dir: &Path,
    uuid_to_ver: &HashMap<String, [u64; 3]>,
) -> Vec<String> {
    let mut updated = Vec::new();
    if uuid_to_ver.is_empty() || !target_dir.is_dir() || is_windows_reparse_point(target_dir) {
        return updated;
    }
    for world_file in ["world_behavior_packs.json", "world_resource_packs.json"] {
        let wf = target_dir.join(world_file);
        if !wf.is_file() || is_windows_reparse_point(&wf) {
            continue;
        }
        let Some(Value::Array(mut wdata)) = read_json_safe(&wf) else {
            continue;
        };
        let mut changed = false;
        for entry in &mut wdata {
            if let Some(obj) = entry.as_object_mut() {
                if let Some(pid) = obj.get("pack_id").and_then(|v| v.as_str()) {
                    if let Some(&new_v) = uuid_to_ver.get(pid) {
                        let new_val = json!([new_v[0], new_v[1], new_v[2]]);
                        if obj.get("version") != Some(&new_val) {
                            obj.insert("version".into(), new_val);
                            changed = true;
                        }
                    }
                }
            }
        }
        if changed {
            if let Ok(text) = serde_json::to_string_pretty(&Value::Array(wdata)) {
                if std::fs::write(&wf, format!("{text}\n").as_bytes()).is_ok() {
                    updated.push(wf.to_string_lossy().into_owned());
                }
            }
        }
    }
    updated
}

pub fn bump_pack_versions(
    project_dir: &Path,
    bump: &str,
    explicit_version: Option<&Value>,
) -> Result<Value, String> {
    assert_not_protected_mc_junction(project_dir)?;
    let packs = find_pack_dirs(project_dir);
    let all_packs: Vec<PathBuf> = packs
        .behavior_packs
        .into_iter()
        .chain(packs.resource_packs)
        .collect();
    if all_packs.is_empty() {
        return Err(format!(
            "No behavior or resource packs found in {}",
            project_dir.display()
        ));
    }

    let explicit = match explicit_version {
        Some(v) => match parse_version_triplet(Some(v)) {
            Some(t) => Some(t),
            None => {
                return Err(
                    "explicit_version must be a 3-integer list [major, minor, patch]".into(),
                )
            }
        },
        None => None,
    };

    let mut current_max = [0u64, 0, 0];
    let mut pack_uuids: HashSet<String> = HashSet::new();
    for pd in &all_packs {
        for fname in ["manifest.json", "pack_manifest.json"] {
            let mf = pd.join(fname);
            if let Some(data) = read_json_safe(&mf) {
                if let Some(header) = data.get("header").and_then(|v| v.as_object()) {
                    if let Some(u) = header.get("uuid").and_then(|v| v.as_str()) {
                        pack_uuids.insert(u.to_string());
                    }
                    if let Some(hv) = parse_version_triplet(header.get("version")) {
                        if hv > current_max {
                            current_max = hv;
                        }
                    }
                }
            }
        }
    }

    let new_ver = increment_version(current_max, bump, explicit)?;
    if new_ver <= current_max {
        return Err(format!(
            "New version {:?} must be strictly greater than current highest version {:?} (NetEase submission rule: prevents error code 42).",
            new_ver, current_max
        ));
    }
    let new_ver_val = json!([new_ver[0], new_ver[1], new_ver[2]]);

    let mut updated_files: Vec<String> = Vec::new();
    let mut uuid_to_ver: HashMap<String, [u64; 3]> = HashMap::new();

    for pd in &all_packs {
        for fname in ["manifest.json", "pack_manifest.json"] {
            let mf = pd.join(fname);
            let Some(Value::Object(mut data)) = read_json_safe(&mf) else {
                continue;
            };
            if let Some(header) = data.get_mut("header").and_then(|v| v.as_object_mut()) {
                header.insert("version".into(), new_ver_val.clone());
                if let Some(u) = header.get("uuid").and_then(|v| v.as_str()) {
                    uuid_to_ver.insert(u.to_string(), new_ver);
                }
            }
            if let Some(mods) = data.get_mut("modules").and_then(|v| v.as_array_mut()) {
                for m in mods {
                    if let Some(mo) = m.as_object_mut() {
                        mo.insert("version".into(), new_ver_val.clone());
                    }
                }
            }
            if let Some(deps) = data.get_mut("dependencies").and_then(|v| v.as_array_mut()) {
                for d in deps {
                    if let Some(do_obj) = d.as_object_mut() {
                        let du = do_obj
                            .get("uuid")
                            .and_then(|v| v.as_str())
                            .unwrap_or("");
                        if pack_uuids.contains(du) {
                            do_obj.insert("version".into(), new_ver_val.clone());
                        }
                    }
                }
            }
            let txt = serde_json::to_string_pretty(&Value::Object(data))
                .map_err(|e| format!("JSON serialize error: {e}"))?
                + "\n";
            std::fs::write(&mf, txt.as_bytes())
                .map_err(|e| format!("Failed writing {}: {e}", mf.display()))?;
            updated_files.push(mf.to_string_lossy().into_owned());
        }
    }

    updated_files.extend(sync_world_pack_versions_in_dir(project_dir, &uuid_to_ver));

    let mut u_map = Map::new();
    for (k, v) in &uuid_to_ver {
        u_map.insert(k.clone(), json!([v[0], v[1], v[2]]));
    }

    Ok(json!({
        "ok": true,
        "previous_max_version": [current_max[0], current_max[1], current_max[2]],
        "new_version": [new_ver[0], new_ver[1], new_ver[2]],
        "uuid_to_version": Value::Object(u_map),
        "updated_files": updated_files,
    }))
}

pub fn package_upload_zip(
    project_dir: &Path,
    output_dir: Option<&Path>,
    archive_prefix: Option<&str>,
    clean_old_zips: bool,
) -> Result<Value, String> {
    assert_not_protected_mc_junction(project_dir)?;
    if let Some(od) = output_dir {
        assert_not_protected_mc_junction(od)?;
    }
    let packs = find_pack_dirs(project_dir);
    let mut tagged_packs: Vec<(&str, PathBuf)> = Vec::new();
    for p in packs.behavior_packs {
        tagged_packs.push(("behavior", p));
    }
    for p in packs.resource_packs {
        tagged_packs.push(("resource", p));
    }
    if tagged_packs.is_empty() {
        return Err(format!(
            "No behavior or resource packs found in {}",
            project_dir.display()
        ));
    }

    let mut ver: Option<[u64; 3]> = None;
    for (_, pd) in &tagged_packs {
        let data = read_json_safe(&pd.join("manifest.json"))
            .or_else(|| read_json_safe(&pd.join("pack_manifest.json")));
        if let Some(d) = data {
            if let Some(hv) = parse_version_triplet(d.get("header").and_then(|h| h.get("version")))
            {
                if ver.map_or(true, |cur| hv > cur) {
                    ver = Some(hv);
                }
            }
        }
    }
    let ver = ver.unwrap_or([1, 0, 0]);
    let ver_str = format!("{}.{}.{}", ver[0], ver[1], ver[2]);

    let details = get_project_details(project_dir);
    let proj_name = project_dir
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| "mod".into());
    let raw_name = archive_prefix
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .or_else(|| {
            details
                .get("name")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string())
        })
        .unwrap_or_else(|| proj_name.clone());
    let bad_re = Regex::new(r#"[<>:"/\\|?*]+"#).unwrap();
    let safe_name = bad_re.replace_all(&raw_name, "_").trim().to_string();
    let safe_name = if safe_name.is_empty() {
        proj_name
    } else {
        safe_name
    };

    let out_dir = output_dir
        .map(canonical_clean)
        .unwrap_or_else(|| canonical_clean(project_dir));
    std::fs::create_dir_all(&out_dir)
        .map_err(|e| format!("Failed creating output dir {}: {e}", out_dir.display()))?;
    let zip_path = out_dir.join(format!("{safe_name}_上传用_v{ver_str}.zip"));

    let old_pat = format!("{safe_name}_上传用_v*.zip");
    let mut existing_old: Vec<PathBuf> = std::fs::read_dir(&out_dir)
        .map(|rd| {
            rd.filter_map(|e| e.ok())
                .map(|e| e.path())
                .filter(|p| {
                    p.is_file()
                        && p.file_name()
                            .and_then(|s| s.to_str())
                            .map(|n| glob_match(&old_pat, n))
                            .unwrap_or(false)
                        && canonical_clean(p) != canonical_clean(&zip_path)
                })
                .collect()
        })
        .unwrap_or_default();
    existing_old.sort();

    let mut removed_old: Vec<String> = Vec::new();
    if clean_old_zips {
        for old_p in &existing_old {
            if std::fs::remove_file(old_p).is_ok() {
                removed_old.push(old_p.to_string_lossy().into_owned());
            }
        }
    }

    // Unique NetEase-compliant top-level roots
    let mut used_roots: HashSet<String> = HashSet::new();
    let mut resolved_roots: Vec<(String, String, PathBuf)> = Vec::new();
    for (kind, pack_dir) in tagged_packs {
        let dir_name = pack_dir
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_else(|| "pack".into());
        let low = dir_name.to_lowercase();
        let prefix = if kind == "behavior" {
            "behavior_pack_"
        } else {
            "resource_pack_"
        };
        let base_root = if (kind == "behavior" && low.starts_with("behavior_pack"))
            || (kind == "resource" && low.starts_with("resource_pack"))
        {
            dir_name
        } else {
            format!("{prefix}{dir_name}")
        };
        let mut candidate = base_root.clone();
        let mut idx = 2usize;
        while used_roots.contains(&candidate.to_lowercase()) {
            candidate = format!("{base_root}_{idx}");
            idx += 1;
        }
        used_roots.insert(candidate.to_lowercase());
        resolved_roots.push((kind.to_string(), candidate, pack_dir));
    }

    // NetEase Portal Error Code 24 (ResourcePackUnvalid) pre-flight structure checks
    let mut structure_warnings: Vec<String> = Vec::new();
    for (kind, root_name, pack_dir) in &resolved_roots {
        if kind == "behavior" {
            if !pack_dir.join("entities").is_dir() {
                structure_warnings.push(format!(
                    "NETEASE-ERR24: Behavior pack '{root_name}' lacks an 'entities/' folder (NetEase Portal audit Error Code 24 requires 'entities/' in behavior_pack even for script/item-only mods; add a non-spawnable placeholder entity JSON)."
                ));
            }
        } else if kind == "resource" {
            let has_tex_or_shader = pack_dir.join("textures").is_dir()
                || pack_dir.join("shader").is_dir()
                || pack_dir.join("shaders").is_dir();
            if !has_tex_or_shader {
                structure_warnings.push(format!(
                    "NETEASE-ERR24: Resource pack '{root_name}' lacks a 'textures/' or 'shader/' folder (NetEase Portal audit Error Code 24)."
                ));
            }
        }
    }

    let mut included_dirs: Vec<String> = Vec::new();
    let mut included_files: Vec<String> = Vec::new();
    {
        let file = File::create(&zip_path)
            .map_err(|e| format!("Failed creating zip {}: {e}", zip_path.display()))?;
        let mut zf = ZipWriter::new(file);
        let dir_opts = SimpleFileOptions::default().compression_method(CompressionMethod::Stored);
        let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Deflated);

        for (_kind, root_name, pack_dir) in &resolved_roots {
            let root_dir_arc = format!("{root_name}/");
            zf.add_directory(&root_dir_arc, dir_opts)
                .map_err(|e| format!("Zip dir write error on {root_dir_arc}: {e}"))?;
            included_dirs.push(root_dir_arc);

            let mut dir_entries: Vec<PathBuf> = Vec::new();
            let mut file_entries: Vec<PathBuf> = Vec::new();
            for entry in WalkDir::new(pack_dir)
                .into_iter()
                .filter_entry(|e| {
                    if e.depth() == 0 {
                        return true;
                    }
                    if e.file_type().is_dir() {
                        return !is_excluded_dir_name(&e.file_name().to_string_lossy());
                    }
                    true
                })
                .filter_map(|e| e.ok())
            {
                if entry.depth() == 0 {
                    continue;
                }
                if entry.file_type().is_dir() {
                    dir_entries.push(entry.into_path());
                } else if entry.file_type().is_file() {
                    file_entries.push(entry.into_path());
                }
            }
            dir_entries.sort();
            file_entries.sort();

            for d in dir_entries {
                let Ok(rel) = d.strip_prefix(pack_dir) else {
                    continue;
                };
                let rel_posix = path_to_posix(rel);
                if rel_posix.is_empty() {
                    continue;
                }
                let dir_arc = format!("{root_name}/{rel_posix}/");
                zf.add_directory(&dir_arc, dir_opts)
                    .map_err(|e| format!("Zip dir write error on {dir_arc}: {e}"))?;
                included_dirs.push(dir_arc);
            }

            for f in file_entries {
                let fname = f
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_default();
                if is_excluded_file_name(&fname) || has_ext_in(&f, EXCLUDED_PACK_EXTS) {
                    continue;
                }
                let Ok(rel) = f.strip_prefix(pack_dir) else {
                    continue;
                };
                let rel_posix = path_to_posix(rel);
                let arcname = format!("{root_name}/{rel_posix}");
                zf.start_file(&arcname, opts)
                    .map_err(|e| format!("Zip write error on {arcname}: {e}"))?;
                let bytes = std::fs::read(&f)
                    .map_err(|e| format!("Failed reading {}: {e}", f.display()))?;
                zf.write_all(&bytes)
                    .map_err(|e| format!("Zip write error on {arcname}: {e}"))?;
                included_files.push(arcname);
            }
        }
        zf.finish()
            .map_err(|e| format!("Failed finalizing zip {}: {e}", zip_path.display()))?;
    }

    // Full CRC integrity check (equivalent to Python's zipfile.testzip())
    {
        let file = File::open(&zip_path)
            .map_err(|e| format!("Failed reopening zip for verification: {e}"))?;
        let mut archive = ZipArchive::new(file)
            .map_err(|e| format!("Zip integrity check failed (invalid archive): {e}"))?;
        let mut buf = Vec::new();
        for i in 0..archive.len() {
            let mut member = archive
                .by_index(i)
                .map_err(|e| format!("Zip integrity check failed at index {i}: {e}"))?;
            buf.clear();
            member.read_to_end(&mut buf).map_err(|e| {
                format!(
                    "Zip integrity check failed on member {}: {e}",
                    member.name()
                )
            })?;
        }
    }

    let size_bytes = std::fs::metadata(&zip_path).map(|m| m.len()).unwrap_or(0);
    let remaining_old: Vec<String> = existing_old
        .iter()
        .filter(|p| p.exists())
        .map(|p| p.to_string_lossy().into_owned())
        .collect();
    let pack_roots: Vec<String> = resolved_roots.into_iter().map(|(_, r, _)| r).collect();

    Ok(json!({
        "ok": true,
        "zip_path": zip_path.to_string_lossy(),
        "version": [ver[0], ver[1], ver[2]],
        "pack_roots": pack_roots,
        "dir_count": included_dirs.len(),
        "file_count": included_files.len(),
        "size_bytes": size_bytes,
        "testzip_passed": true,
        "structure_warnings": structure_warnings,
        "remaining_old_zips": remaining_old,
        "removed_old_zips": removed_old,
    }))
}
