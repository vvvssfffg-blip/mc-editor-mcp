use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use chrono::Local;
use regex::Regex;
use serde_json::{json, Map, Value};
use similar::TextDiff;
use walkdir::WalkDir;

use crate::util::{
    get_state_root, now_unix_secs, path_to_posix, read_json_safe, sha256_file,
};
use crate::workspace::{
    assert_not_protected_mc_junction, canonical_clean, find_pack_dirs, has_ext_in,
    is_excluded_dir_name, is_excluded_file_name, safe_resolve_inside, EXCLUDED_PACK_EXTS,
};

const TEXT_DIFF_EXTS: &[&str] = &[
    ".py", ".json", ".lang", ".txt", ".md", ".mcfunction", ".material", ".vertex", ".fragment",
    ".glsl", ".hlsl",
];

fn checkpoint_id_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[A-Za-z0-9_-]{1,80}$").unwrap())
}

pub fn get_checkpoints_dir() -> PathBuf {
    let d = get_state_root().join("checkpoints");
    let _ = std::fs::create_dir_all(&d);
    d
}

fn resolve_checkpoint_dir(root: &Path, checkpoint_id: &str) -> Result<PathBuf, String> {
    if !checkpoint_id_re().is_match(checkpoint_id) {
        return Err(format!(
            "Invalid checkpoint_id '{checkpoint_id}'. Must match ^[A-Za-z0-9_-]{{1,80}}$."
        ));
    }
    safe_resolve_inside(root, checkpoint_id)
}

fn collect_pack_files(project_dir: &Path) -> BTreeMap<String, PathBuf> {
    let packs = find_pack_dirs(project_dir);
    let mut files = BTreeMap::new();
    let proj_clean = canonical_clean(project_dir);

    for pd in packs
        .behavior_packs
        .into_iter()
        .chain(packs.resource_packs)
    {
        for entry in WalkDir::new(&pd)
            .sort_by_file_name()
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
            if !entry.file_type().is_file() {
                continue;
            }
            let f = entry.path();
            let fname = entry.file_name().to_string_lossy();
            if is_excluded_file_name(&fname) || has_ext_in(f, EXCLUDED_PACK_EXTS) {
                continue;
            }
            let fc = canonical_clean(f);
            if let Ok(rel) = fc.strip_prefix(&proj_clean) {
                files.insert(path_to_posix(rel), fc);
            }
        }
    }

    for wf_name in ["world_behavior_packs.json", "world_resource_packs.json"] {
        let wf = proj_clean.join(wf_name);
        if wf.is_file() {
            files.insert(wf_name.to_string(), wf);
        }
    }
    files
}

pub fn create_checkpoint(
    project_dir: &Path,
    label: &str,
    checkpoints_root: Option<&Path>,
) -> Result<Value, String> {
    assert_not_protected_mc_junction(project_dir)?;
    let root = checkpoints_root
        .map(PathBuf::from)
        .unwrap_or_else(get_checkpoints_dir);
    std::fs::create_dir_all(&root)
        .map_err(|e| format!("Failed creating checkpoints root: {e}"))?;

    let mut rand_bytes = [0u8; 4];
    let _ = getrandom::getrandom(&mut rand_bytes);
    let ts = Local::now().format("%Y%m%d_%H%M%S");
    let cp_id = format!("{}_{}", ts, hex::encode(rand_bytes));
    let cp_dir = resolve_checkpoint_dir(&root, &cp_id)?;
    let files_dir = cp_dir.join("files");
    std::fs::create_dir_all(&files_dir)
        .map_err(|e| format!("Failed creating checkpoint files dir: {e}"))?;

    let current_files = collect_pack_files(project_dir);
    let mut manifest_files = Map::new();
    let mut total_bytes = 0u64;

    for (rel, src) in &current_files {
        let dst = safe_resolve_inside(&files_dir, rel)?;
        if let Some(parent) = dst.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("Failed creating dir {}: {e}", parent.display()))?;
        }
        std::fs::copy(src, &dst)
            .map_err(|e| format!("Failed copying {}: {e}", src.display()))?;
        let size = std::fs::metadata(src).map(|m| m.len()).unwrap_or(0);
        total_bytes += size;
        manifest_files.insert(
            rel.clone(),
            json!({
                "sha256": sha256_file(src)?,
                "size": size,
            }),
        );
    }

    let proj_clean = canonical_clean(project_dir);
    let final_label = if label.is_empty() {
        format!("Checkpoint {cp_id}")
    } else {
        label.to_string()
    };
    let work_id = proj_clean
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default();

    let meta = json!({
        "checkpoint_id": cp_id,
        "label": final_label,
        "project_path": proj_clean.to_string_lossy(),
        "work_id": work_id,
        "created_at": now_unix_secs(),
        "file_count": manifest_files.len(),
        "total_bytes": total_bytes,
        "files": Value::Object(manifest_files),
    });
    let meta_txt = serde_json::to_string_pretty(&meta)
        .map_err(|e| format!("JSON serialize error: {e}"))?;
    std::fs::write(cp_dir.join("meta.json"), meta_txt.as_bytes())
        .map_err(|e| format!("Failed writing checkpoint meta.json: {e}"))?;

    Ok(json!({
        "ok": true,
        "checkpoint_id": cp_id,
        "label": final_label,
        "project_path": proj_clean.to_string_lossy(),
        "file_count": current_files.len(),
        "total_bytes": total_bytes,
    }))
}

pub fn list_checkpoints(project_dir: Option<&Path>, checkpoints_root: Option<&Path>) -> Vec<Value> {
    let root = checkpoints_root
        .map(PathBuf::from)
        .unwrap_or_else(get_checkpoints_dir);
    if !root.is_dir() {
        return Vec::new();
    }
    let target_path = project_dir.map(|p| canonical_clean(p).to_string_lossy().to_lowercase());

    let Ok(rd) = std::fs::read_dir(&root) else {
        return Vec::new();
    };
    let mut items: Vec<(f64, Value)> = Vec::new();
    for entry in rd.filter_map(|e| e.ok()) {
        let cp_dir = entry.path();
        let meta_file = cp_dir.join("meta.json");
        let Some(meta) = read_json_safe(&meta_file) else {
            continue;
        };
        if let Some(ref tp) = target_path {
            let mp = meta
                .get("project_path")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_lowercase();
            if &mp != tp {
                continue;
            }
        }
        let created_at = meta
            .get("created_at")
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0);
        let fallback_id = cp_dir
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        items.push((
            created_at,
            json!({
                "checkpoint_id": meta.get("checkpoint_id").and_then(|v| v.as_str()).unwrap_or(&fallback_id),
                "label": meta.get("label").and_then(|v| v.as_str()).unwrap_or(""),
                "project_path": meta.get("project_path").cloned().unwrap_or(Value::Null),
                "work_id": meta.get("work_id").cloned().unwrap_or(Value::Null),
                "created_at": created_at,
                "file_count": meta.get("file_count").and_then(|v| v.as_u64()).unwrap_or(0),
                "total_bytes": meta.get("total_bytes").and_then(|v| v.as_u64()).unwrap_or(0),
            }),
        ));
    }
    items.sort_by(|a, b| {
        b.0.partial_cmp(&a.0)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    items.into_iter().map(|(_, v)| v).collect()
}

pub fn diff_checkpoint(
    checkpoint_id: &str,
    project_dir: Option<&Path>,
    include_text_diff: bool,
    max_diff_lines: usize,
    checkpoints_root: Option<&Path>,
) -> Result<Value, String> {
    let root = checkpoints_root
        .map(PathBuf::from)
        .unwrap_or_else(get_checkpoints_dir);
    let cp_dir = resolve_checkpoint_dir(&root, checkpoint_id)?;
    let meta_file = cp_dir.join("meta.json");
    if !meta_file.is_file() {
        return Err(format!("Checkpoint not found: {checkpoint_id}"));
    }
    let meta = read_json_safe(&meta_file)
        .ok_or_else(|| format!("Invalid meta.json for checkpoint {checkpoint_id}"))?;

    let raw_target = match project_dir {
        Some(p) => p.to_path_buf(),
        None => PathBuf::from(
            meta.get("project_path")
                .and_then(|v| v.as_str())
                .unwrap_or(""),
        ),
    };
    assert_not_protected_mc_junction(&raw_target)?;
    let target_dir = canonical_clean(&raw_target);

    let cp_files = meta
        .get("files")
        .and_then(|v| v.as_object())
        .cloned()
        .unwrap_or_default();
    let cur_files = collect_pack_files(&target_dir);

    let cp_keys: BTreeSet<String> = cp_files.keys().cloned().collect();
    let cur_keys: BTreeSet<String> = cur_files.keys().cloned().collect();

    let added: Vec<String> = cur_keys.difference(&cp_keys).cloned().collect();
    let removed: Vec<String> = cp_keys.difference(&cur_keys).cloned().collect();
    let mut modified: Vec<Value> = Vec::new();

    for rel in cur_keys.intersection(&cp_keys) {
        let cur_path = &cur_files[rel];
        let cur_sha = sha256_file(cur_path)?;
        let old_entry = &cp_files[rel];
        let old_sha = old_entry
            .get("sha256")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        if cur_sha == old_sha {
            continue;
        }
        let mut entry = Map::new();
        entry.insert("file".into(), Value::String(rel.clone()));
        entry.insert(
            "old_size".into(),
            old_entry.get("size").cloned().unwrap_or(Value::from(0)),
        );
        let new_size = std::fs::metadata(cur_path).map(|m| m.len()).unwrap_or(0);
        entry.insert("new_size".into(), Value::from(new_size));

        if include_text_diff && has_ext_in(Path::new(rel), TEXT_DIFF_EXTS) {
            let old_path = safe_resolve_inside(&cp_dir.join("files"), rel)?;
            let old_txt = std::fs::read(&old_path)
                .map(|b| String::from_utf8_lossy(&b).into_owned())
                .unwrap_or_default();
            let new_txt = std::fs::read(cur_path)
                .map(|b| String::from_utf8_lossy(&b).into_owned())
                .unwrap_or_default();
            let diff = TextDiff::from_lines(&old_txt, &new_txt);
            let full_diff = diff
                .unified_diff()
                .context_radius(2)
                .header(&format!("checkpoint:{checkpoint_id}/{rel}"), &format!("current/{rel}"))
                .to_string();
            let diff_lines: Vec<&str> = full_diff.lines().collect();
            if diff_lines.len() > max_diff_lines {
                entry.insert("diff_truncated".into(), Value::Bool(true));
                entry.insert(
                    "diff".into(),
                    Value::String(diff_lines[..max_diff_lines].join("\n") + "\n"),
                );
            } else {
                entry.insert("diff".into(), Value::String(full_diff));
            }
        }
        modified.push(Value::Object(entry));
    }

    Ok(json!({
        "checkpoint_id": checkpoint_id,
        "label": meta.get("label").cloned().unwrap_or(Value::Null),
        "project_path": target_dir.to_string_lossy(),
        "changed": !added.is_empty() || !removed.is_empty() || !modified.is_empty(),
        "added": added,
        "removed": removed,
        "modified_count": modified.len(),
        "modified": modified,
    }))
}

pub fn restore_checkpoint(
    checkpoint_id: &str,
    project_dir: Option<&Path>,
    remove_added_files: bool,
    dry_run: bool,
    allow_cross_project: bool,
    checkpoints_root: Option<&Path>,
) -> Result<Value, String> {
    let root = checkpoints_root
        .map(PathBuf::from)
        .unwrap_or_else(get_checkpoints_dir);
    let cp_dir = resolve_checkpoint_dir(&root, checkpoint_id)?;
    let meta_file = cp_dir.join("meta.json");
    if !meta_file.is_file() {
        return Err(format!("Checkpoint not found: {checkpoint_id}"));
    }
    let meta = read_json_safe(&meta_file)
        .ok_or_else(|| format!("Invalid meta.json for checkpoint {checkpoint_id}"))?;

    let origin_str = meta
        .get("project_path")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let raw_target = match project_dir {
        Some(p) => p.to_path_buf(),
        None => PathBuf::from(origin_str),
    };
    assert_not_protected_mc_junction(&raw_target)?;
    let target_dir = canonical_clean(&raw_target);
    let origin_dir = canonical_clean(Path::new(origin_str));

    let same_proj = if cfg!(windows) {
        target_dir
            .to_string_lossy()
            .eq_ignore_ascii_case(&origin_dir.to_string_lossy())
    } else {
        target_dir == origin_dir
    };
    if !same_proj && !allow_cross_project {
        return Err(format!(
            "Refused cross-project restore: checkpoint '{checkpoint_id}' belongs to '{}', not '{}'. Pass allow_cross_project=True explicitly if intentional.",
            origin_dir.display(),
            target_dir.display()
        ));
    }

    let diff = diff_checkpoint(checkpoint_id, Some(&target_dir), false, 200, Some(&root))?;
    let mut to_restore: Vec<String> = diff
        .get("removed")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect()
        })
        .unwrap_or_default();
    if let Some(mods) = diff.get("modified").and_then(|v| v.as_array()) {
        for m in mods {
            if let Some(f) = m.get("file").and_then(|v| v.as_str()) {
                to_restore.push(f.to_string());
            }
        }
    }
    to_restore.sort();

    let mut to_remove: Vec<String> = if remove_added_files {
        diff.get("added")
            .and_then(|v| v.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|x| x.as_str().map(|s| s.to_string()))
                    .collect()
            })
            .unwrap_or_default()
    } else {
        Vec::new()
    };
    to_remove.sort();

    if dry_run {
        return Ok(json!({
            "ok": true,
            "dry_run": true,
            "checkpoint_id": checkpoint_id,
            "project_path": target_dir.to_string_lossy(),
            "would_restore": to_restore,
            "would_remove": to_remove,
        }));
    }

    let mut restored: Vec<String> = Vec::new();
    for rel in &to_restore {
        let src = safe_resolve_inside(&cp_dir.join("files"), rel)?;
        let dst = safe_resolve_inside(&target_dir, rel)?;
        if let Some(parent) = dst.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("Failed creating dir {}: {e}", parent.display()))?;
        }
        std::fs::copy(&src, &dst)
            .map_err(|e| format!("Failed restoring {rel}: {e}"))?;
        restored.push(rel.clone());
    }

    let mut removed_done: Vec<String> = Vec::new();
    for rel in &to_remove {
        let dst = safe_resolve_inside(&target_dir, rel)?;
        if dst.is_file() {
            std::fs::remove_file(&dst)
                .map_err(|e| format!("Failed removing {rel}: {e}"))?;
            removed_done.push(rel.clone());
        }
    }

    Ok(json!({
        "ok": true,
        "dry_run": false,
        "checkpoint_id": checkpoint_id,
        "project_path": target_dir.to_string_lossy(),
        "restored": restored,
        "removed": removed_done,
    }))
}
