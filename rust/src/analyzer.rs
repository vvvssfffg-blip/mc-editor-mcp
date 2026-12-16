use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use regex::{Regex, RegexBuilder};
use rustpython_parser::ast::{self, Constant, Expr, Ranged, Stmt};
use rustpython_parser::Parse;
use serde_json::{json, Value};
use walkdir::WalkDir;

use crate::util::{
    get_default_editor_dir, glob_match, path_to_posix, read_json_lenient,
};
use crate::workspace::{
    find_pack_dirs, has_ext_in, is_excluded_dir_name, is_excluded_file_name, BINARY_FILE_EXTS,
    EXCLUDED_PACK_EXTS,
};

fn texture_exists(tex_path: &str, res_packs: &[PathBuf]) -> bool {
    let norm = tex_path.replace('\\', "/");
    let norm = norm.trim_start_matches('/');
    if norm.is_empty() {
        return true;
    }
    let cands: Vec<String> = if norm.ends_with(".png")
        || norm.ends_with(".tga")
        || norm.ends_with(".jpg")
        || norm.ends_with(".jpeg")
    {
        vec![norm.to_string()]
    } else {
        vec![format!("{norm}.png"), format!("{norm}.tga")]
    };
    res_packs
        .iter()
        .any(|rp| cands.iter().any(|c| rp.join(c).is_file()))
}

fn is_likely_vanilla_ref(r: &str) -> bool {
    let low = r.replace('\\', "/").to_lowercase();
    if low.starts_with("textures/misc/") || low.starts_with("textures/models/armor/") {
        return true;
    }
    if low.starts_with("textures/entity/")
        || low.starts_with("textures/items/")
        || low.starts_with("textures/blocks/")
        || low.starts_with("textures/ui/")
        || low.starts_with("textures/particle/particles")
    {
        let parts: Vec<&str> = low.split('/').collect();
        if parts.len() == 3 && matches!(parts[1], "items" | "blocks" | "ui") {
            return true;
        }
    }
    for prefix in [
        "geometry.humanoid",
        "geometry.player",
        "geometry.pig",
        "geometry.zombie",
        "geometry.skeleton",
        "geometry.creeper",
        "geometry.cow",
        "geometry.sheep",
        "geometry.chicken",
        "geometry.villager",
        "geometry.arrow",
        "geometry.item_sprite",
        "controller.render.default",
        "controller.render.armor",
        "controller.render.item_default",
        "controller.render.shield",
        "controller.render.player",
        "controller.render.zombie",
        "controller.render.cow",
        "controller.animation.default_custom_shield.",
        "controller.animation.shield.",
        "controller.animation.trident.",
        "controller.animation.bow.",
        "controller.animation.crossbow.",
        "controller.animation.spear.",
        "controller.animation.player.",
        "controller.animation.humanoid.",
        "animation.humanoid.",
        "animation.common.",
        "animation.player.",
        "animation.quadruped.",
        "animation.shield.",
        "animation.trident.",
        "animation.spyglass.",
        "animation.bow.",
        "animation.crossbow.",
        "animation.spear.",
    ] {
        if low.starts_with(prefix) {
            return true;
        }
    }
    false
}

#[derive(Default)]
struct ResourceSymbols {
    geometries: HashSet<String>,
    animations: HashSet<String>,
    animation_controllers: HashSet<String>,
    render_controllers: HashSet<String>,
    item_textures: HashSet<String>,
    terrain_textures: HashSet<String>,
    sounds: HashSet<String>,
}

fn collect_resource_symbols(res_packs: &[PathBuf]) -> ResourceSymbols {
    let mut sym = ResourceSymbols::default();
    for rp in res_packs {
        let models_dir = rp.join("models");
        if models_dir.is_dir() {
            for e in WalkDir::new(&models_dir).into_iter().filter_map(|e| e.ok()) {
                if !e.file_type().is_file()
                    || e.path().extension().and_then(|s| s.to_str()) != Some("json")
                {
                    continue;
                }
                let Some(Value::Object(data)) = read_json_lenient(e.path()) else {
                    continue;
                };
                if let Some(arr) = data.get("minecraft:geometry").and_then(|v| v.as_array()) {
                    for g in arr {
                        if let Some(gid) = g
                            .get("description")
                            .and_then(|d| d.get("identifier"))
                            .and_then(|v| v.as_str())
                        {
                            sym.geometries.insert(gid.to_string());
                        }
                    }
                }
                for k in data.keys() {
                    if k.starts_with("geometry.") {
                        sym.geometries
                            .insert(k.split(':').next().unwrap_or(k).to_string());
                    }
                }
            }
        }

        for (sub, key, set) in [
            ("animations", "animations", &mut sym.animations),
            (
                "animation_controllers",
                "animation_controllers",
                &mut sym.animation_controllers,
            ),
            (
                "render_controllers",
                "render_controllers",
                &mut sym.render_controllers,
            ),
        ] {
            let dir = rp.join(sub);
            if !dir.is_dir() {
                continue;
            }
            for e in WalkDir::new(&dir).into_iter().filter_map(|e| e.ok()) {
                if !e.file_type().is_file()
                    || e.path().extension().and_then(|s| s.to_str()) != Some("json")
                {
                    continue;
                }
                if let Some(obj) = read_json_lenient(e.path())
                    .and_then(|v| v.get(key).and_then(|x| x.as_object()).cloned())
                {
                    for k in obj.keys() {
                        set.insert(k.clone());
                    }
                }
            }
        }

        if let Some(obj) = read_json_lenient(&rp.join("textures").join("item_texture.json"))
            .and_then(|v| v.get("texture_data").and_then(|x| x.as_object()).cloned())
        {
            for k in obj.keys() {
                sym.item_textures.insert(k.clone());
            }
        }

        if let Some(obj) = read_json_lenient(&rp.join("textures").join("terrain_texture.json"))
            .and_then(|v| v.get("texture_data").and_then(|x| x.as_object()).cloned())
        {
            for k in obj.keys() {
                sym.terrain_textures.insert(k.clone());
            }
        }

        if let Some(Value::Object(sdef)) =
            read_json_lenient(&rp.join("sounds").join("sound_definitions.json"))
        {
            let target = sdef
                .get("sound_definitions")
                .and_then(|v| v.as_object())
                .unwrap_or(&sdef);
            for k in target.keys() {
                if k != "format_version" {
                    sym.sounds.insert(k.clone());
                }
            }
        }
    }
    sym
}

fn reg_sys_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r#"\.RegisterSystem\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]"#,
        )
        .unwrap()
    })
}

fn file_defines_class(target_file: &Path, cls_name: &str) -> bool {
    let Ok(raw) = std::fs::read(target_file) else {
        return false;
    };
    let src = String::from_utf8_lossy(&raw);
    let src_clean = src.strip_prefix('\u{feff}').unwrap_or(&src);
    if let Ok(suite) = ast::Suite::parse(src_clean, "<mod>") {
        return suite.iter().any(|s| {
            matches!(s, Stmt::ClassDef(c) if c.name.as_str() == cls_name)
        });
    }
    // Python 2.7 fallback regex
    let pat = format!(r"(?m)^[ \t]*class[ \t]+{}\b", regex::escape(cls_name));
    Regex::new(&pat)
        .map(|r| r.is_match(src_clean))
        .unwrap_or(false)
}

fn collect_top_level_str_consts(stmts: &[Stmt]) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for s in stmts {
        if let Stmt::Assign(a) = s {
            if let Expr::Constant(cc) = a.value.as_ref() {
                if let Constant::Str(ref val) = cc.value {
                    for tgt in &a.targets {
                        if let Expr::Name(n) = tgt {
                            map.insert(n.id.to_string(), val.clone());
                        }
                    }
                }
            }
        }
    }
    map
}

fn load_imported_const_maps(
    stmts: &[Stmt],
    bp: &Path,
    cur_dir: &Path,
) -> (HashMap<String, String>, HashMap<String, HashMap<String, String>>) {
    let mut direct_consts = collect_top_level_str_consts(stmts);
    let mut mod_consts: HashMap<String, HashMap<String, String>> = HashMap::new();

    fn load_module_consts_under(base: &Path, dotted: &str) -> Option<HashMap<String, String>> {
        let mut p = base.to_path_buf();
        for seg in dotted.split('.') {
            if seg.is_empty() {
                return None;
            }
            p.push(seg);
        }
        let py = p.with_extension("py");
        let init_py = p.join("__init__.py");
        let target = if py.is_file() {
            py
        } else if init_py.is_file() {
            init_py
        } else {
            return None;
        };
        let raw = std::fs::read(&target).ok()?;
        let src = String::from_utf8_lossy(&raw);
        let clean = src.strip_prefix('\u{feff}').unwrap_or(&src);
        let suite = ast::Suite::parse(clean, "<const>").ok()?;
        Some(collect_top_level_str_consts(&suite))
    }

    fn load_module_consts(bp: &Path, cur_dir: &Path, dotted: &str, level: usize) -> Option<HashMap<String, String>> {
        if level > 0 {
            let mut base = cur_dir.to_path_buf();
            for _ in 1..level {
                base = base.parent()?.to_path_buf();
            }
            return load_module_consts_under(&base, dotted);
        }
        load_module_consts_under(bp, dotted).or_else(|| load_module_consts_under(cur_dir, dotted))
    }

    for s in stmts {
        match s {
            Stmt::Import(imp) => {
                for alias in &imp.names {
                    let mod_name = alias.name.as_str();
                    let local_name = alias
                        .asname
                        .as_ref()
                        .map(|a| a.as_str())
                        .unwrap_or_else(|| mod_name.split('.').next().unwrap_or(mod_name));
                    if let Some(m) = load_module_consts(bp, cur_dir, mod_name, 0) {
                        mod_consts.insert(local_name.to_string(), m);
                    }
                }
            }
            Stmt::ImportFrom(imp) => {
                let level = imp.level.map(|l| l.to_usize()).unwrap_or(0);
                if let Some(ref base_mod) = imp.module {
                    let base_str = base_mod.as_str();
                    let base_consts = load_module_consts(bp, cur_dir, base_str, level);
                    for alias in &imp.names {
                        let name = alias.name.as_str();
                        let local = alias.asname.as_ref().map(|a| a.as_str()).unwrap_or(name);
                        let sub_dotted = format!("{base_str}.{name}");
                        if let Some(sub_m) = load_module_consts(bp, cur_dir, &sub_dotted, level) {
                            mod_consts.insert(local.to_string(), sub_m);
                        } else if let Some(ref bm) = base_consts {
                            if let Some(val) = bm.get(name) {
                                direct_consts.insert(local.to_string(), val.clone());
                            }
                        }
                    }
                } else if level > 0 {
                    for alias in &imp.names {
                        let name = alias.name.as_str();
                        let local = alias.asname.as_ref().map(|a| a.as_str()).unwrap_or(name);
                        if let Some(sub_m) = load_module_consts(bp, cur_dir, name, level) {
                            mod_consts.insert(local.to_string(), sub_m);
                        }
                    }
                }
            }
            _ => {}
        }
    }
    (direct_consts, mod_consts)
}

fn resolve_str_expr(
    e: &Expr,
    direct: &HashMap<String, String>,
    mods: &HashMap<String, HashMap<String, String>>,
) -> Option<String> {
    match e {
        Expr::Constant(cc) => match &cc.value {
            Constant::Str(s) => Some(s.clone()),
            _ => None,
        },
        Expr::Name(n) => direct.get(n.id.as_str()).cloned(),
        Expr::Attribute(a) => {
            if let Expr::Name(base) = a.value.as_ref() {
                mods.get(base.id.as_str())
                    .and_then(|m| m.get(a.attr.as_str()))
                    .cloned()
            } else {
                None
            }
        }
        _ => None,
    }
}

fn collect_register_calls_in_stmts(
    stmts: &[Stmt],
    line_starts: &[usize],
    direct: &HashMap<String, String>,
    mods: &HashMap<String, HashMap<String, String>>,
    out: &mut Vec<(usize, String, String, String)>,
) {
    fn line_of(starts: &[usize], off: usize) -> usize {
        match starts.binary_search(&off) {
            Ok(i) => i + 1,
            Err(i) => i,
        }
    }

    fn walk_expr(
        e: &Expr,
        starts: &[usize],
        direct: &HashMap<String, String>,
        mods: &HashMap<String, HashMap<String, String>>,
        out: &mut Vec<(usize, String, String, String)>,
    ) {
        match e {
            Expr::Call(c) => {
                if let Expr::Attribute(a) = c.func.as_ref() {
                    if a.attr.as_str() == "RegisterSystem" && c.args.len() >= 3 {
                        if let Some(cls_path) = resolve_str_expr(&c.args[2], direct, mods) {
                            let ns = resolve_str_expr(&c.args[0], direct, mods)
                                .unwrap_or_else(|| "<dynamic>".into());
                            let sys = resolve_str_expr(&c.args[1], direct, mods)
                                .unwrap_or_else(|| "<dynamic>".into());
                            let ln = line_of(starts, usize::from(c.range().start()));
                            out.push((ln, ns, sys, cls_path.trim().to_string()));
                        }
                    }
                }
                walk_expr(&c.func, starts, direct, mods, out);
                for arg in &c.args {
                    walk_expr(arg, starts, direct, mods, out);
                }
                for kw in &c.keywords {
                    walk_expr(&kw.value, starts, direct, mods, out);
                }
            }
            Expr::BoolOp(b) => {
                for v in &b.values {
                    walk_expr(v, starts, direct, mods, out);
                }
            }
            Expr::BinOp(b) => {
                walk_expr(&b.left, starts, direct, mods, out);
                walk_expr(&b.right, starts, direct, mods, out);
            }
            Expr::UnaryOp(u) => walk_expr(&u.operand, starts, direct, mods, out),
            Expr::IfExp(i) => {
                walk_expr(&i.test, starts, direct, mods, out);
                walk_expr(&i.body, starts, direct, mods, out);
                walk_expr(&i.orelse, starts, direct, mods, out);
            }
            Expr::List(l) => {
                for x in &l.elts {
                    walk_expr(x, starts, direct, mods, out);
                }
            }
            Expr::Tuple(t) => {
                for x in &t.elts {
                    walk_expr(x, starts, direct, mods, out);
                }
            }
            Expr::Dict(d) => {
                for k in d.keys.iter().flatten() {
                    walk_expr(k, starts, direct, mods, out);
                }
                for v in &d.values {
                    walk_expr(v, starts, direct, mods, out);
                }
            }
            Expr::Attribute(a) => walk_expr(&a.value, starts, direct, mods, out),
            Expr::Subscript(s) => {
                walk_expr(&s.value, starts, direct, mods, out);
                walk_expr(&s.slice, starts, direct, mods, out);
            }
            _ => {}
        }
    }

    for s in stmts {
        match s {
            Stmt::FunctionDef(f) => collect_register_calls_in_stmts(&f.body, line_starts, direct, mods, out),
            Stmt::AsyncFunctionDef(f) => collect_register_calls_in_stmts(&f.body, line_starts, direct, mods, out),
            Stmt::ClassDef(c) => collect_register_calls_in_stmts(&c.body, line_starts, direct, mods, out),
            Stmt::If(i) => {
                collect_register_calls_in_stmts(&i.body, line_starts, direct, mods, out);
                collect_register_calls_in_stmts(&i.orelse, line_starts, direct, mods, out);
            }
            Stmt::For(f) => {
                collect_register_calls_in_stmts(&f.body, line_starts, direct, mods, out);
                collect_register_calls_in_stmts(&f.orelse, line_starts, direct, mods, out);
            }
            Stmt::While(w) => {
                collect_register_calls_in_stmts(&w.body, line_starts, direct, mods, out);
                collect_register_calls_in_stmts(&w.orelse, line_starts, direct, mods, out);
            }
            Stmt::With(w) => collect_register_calls_in_stmts(&w.body, line_starts, direct, mods, out),
            Stmt::Try(t) => {
                collect_register_calls_in_stmts(&t.body, line_starts, direct, mods, out);
                for h in &t.handlers {
                    let ast::ExceptHandler::ExceptHandler(eh) = h;
                    collect_register_calls_in_stmts(&eh.body, line_starts, direct, mods, out);
                }
                collect_register_calls_in_stmts(&t.orelse, line_starts, direct, mods, out);
                collect_register_calls_in_stmts(&t.finalbody, line_starts, direct, mods, out);
            }
            Stmt::Expr(e) => walk_expr(&e.value, line_starts, direct, mods, out),
            Stmt::Assign(a) => walk_expr(&a.value, line_starts, direct, mods, out),
            Stmt::Return(r) => {
                if let Some(ref v) = r.value {
                    walk_expr(v, line_starts, direct, mods, out);
                }
            }
            _ => {}
        }
    }
}

fn check_modmain_registrations(beh_packs: &[PathBuf], project_dir: &Path) -> (Vec<Value>, Vec<Value>) {
    let mut systems: Vec<Value> = Vec::new();
    let mut broken: Vec<Value> = Vec::new();
    let mut seen_calls: HashSet<(String, usize, String)> = HashSet::new();

    for bp in beh_packs {
        let mut py_files: Vec<PathBuf> = WalkDir::new(bp)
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
            .filter(|e| {
                e.file_type().is_file()
                    && e.path()
                        .extension()
                        .and_then(|s| s.to_str())
                        .map(|ext| ext.eq_ignore_ascii_case("py"))
                        .unwrap_or(false)
            })
            .map(|e| e.into_path())
            .collect();
        py_files.sort();

        for f in py_files {
            let Ok(raw) = std::fs::read(&f) else {
                continue;
            };
            let src_text = String::from_utf8_lossy(&raw);
            if !src_text.contains("RegisterSystem") {
                continue;
            }
            let src_clean = src_text.strip_prefix('\u{feff}').unwrap_or(&src_text);
            let rel_proj = f
                .strip_prefix(project_dir)
                .map(path_to_posix)
                .unwrap_or_else(|_| f.to_string_lossy().into_owned());

            let mut reg_calls: Vec<(usize, String, String, String)> = Vec::new();
            let mut starts = vec![0usize];
            for (i, b) in src_clean.bytes().enumerate() {
                if b == b'\n' {
                    starts.push(i + 1);
                }
            }
            if let Ok(suite) = ast::Suite::parse(src_clean, &rel_proj) {
                let cur_dir = f.parent().unwrap_or(bp);
                let (direct_consts, mod_consts) = load_imported_const_maps(&suite, bp, cur_dir);
                collect_register_calls_in_stmts(&suite, &starts, &direct_consts, &mod_consts, &mut reg_calls);
            } else {
                // Python 2.7 fallback
                let re = reg_sys_re();
                for (idx, ln) in src_clean.lines().enumerate() {
                    for caps in re.captures_iter(ln) {
                        reg_calls.push((
                            idx + 1,
                            caps[1].to_string(),
                            caps[2].to_string(),
                            caps[3].trim().to_string(),
                        ));
                    }
                }
            }

            for (lineno, ns_val, sys_val, cls_path) in reg_calls {
                let sig = (rel_proj.clone(), lineno, cls_path.clone());
                if !seen_calls.insert(sig) {
                    continue;
                }
                let parts: Vec<&str> = cls_path.split('.').collect();
                if parts.len() < 2 {
                    broken.push(json!({
                        "category": "modmain_system",
                        "source": rel_proj,
                        "line": lineno,
                        "ref": cls_path,
                        "message": format!("Invalid RegisterSystem clsPath '{cls_path}' (expected 'pkg.mod.ClassName')."),
                    }));
                    continue;
                }
                let cls_name = parts[parts.len() - 1];
                let mod_parts = &parts[..parts.len() - 1];
                let mut mod_file = bp.clone();
                for p in mod_parts {
                    mod_file.push(p);
                }
                let py_file = mod_file.with_extension("py");
                let init_file = mod_file.join("__init__.py");
                let target_file = if py_file.is_file() {
                    Some(py_file.clone())
                } else if init_file.is_file() {
                    Some(init_file)
                } else {
                    None
                };

                let exists = target_file.is_some();
                let cls_found = target_file
                    .as_ref()
                    .map(|tf| file_defines_class(tf, cls_name))
                    .unwrap_or(false);

                systems.push(json!({
                    "source": rel_proj,
                    "line": lineno,
                    "namespace": ns_val,
                    "system_name": sys_val,
                    "cls_path": cls_path,
                    "module_exists": exists,
                    "class_found": cls_found,
                }));

                if !exists {
                    let exp_rel = py_file
                        .strip_prefix(bp)
                        .map(path_to_posix)
                        .unwrap_or_else(|_| py_file.to_string_lossy().into_owned());
                    broken.push(json!({
                        "category": "modmain_system",
                        "source": rel_proj,
                        "line": lineno,
                        "ref": cls_path,
                        "message": format!("RegisterSystem module file not found for '{cls_path}' (expected {exp_rel})."),
                    }));
                } else if !cls_found {
                    let tf = target_file.unwrap();
                    let tf_rel = tf
                        .strip_prefix(bp)
                        .map(path_to_posix)
                        .unwrap_or_else(|_| tf.to_string_lossy().into_owned());
                    broken.push(json!({
                        "category": "modmain_system",
                        "source": rel_proj,
                        "line": lineno,
                        "ref": cls_path,
                        "message": format!("Class '{cls_name}' not found in '{tf_rel}'."),
                    }));
                }
            }
        }
    }

    (systems, broken)
}

fn check_ui_references(res_packs: &[PathBuf], project_dir: &Path) -> (Value, Vec<Value>) {
    let mut ui_defs_count = 0usize;
    let mut screens: Vec<Value> = Vec::new();
    let mut namespaces: Vec<String> = Vec::new();
    let mut broken: Vec<Value> = Vec::new();

    fn walk_ui_textures(
        obj: &Value,
        rel_f: &str,
        ctrl_path: &str,
        res_packs: &[PathBuf],
        broken: &mut Vec<Value>,
    ) {
        match obj {
            Value::Object(map) => {
                if let Some(tex) = map.get("texture").and_then(|v| v.as_str()) {
                    if !tex.is_empty() && !tex.starts_with('$') && !is_likely_vanilla_ref(tex) {
                        if !texture_exists(tex, res_packs) {
                            broken.push(json!({
                                "category": "ui_texture",
                                "source": rel_f,
                                "ref": tex,
                                "message": format!("UI control '{ctrl_path}' references missing texture '{tex}'."),
                            }));
                        }
                    }
                }
                if let Some(arr) = map.get("controls").and_then(|v| v.as_array()) {
                    for item in arr {
                        if let Some(im) = item.as_object() {
                            for (ck, cv) in im {
                                walk_ui_textures(
                                    cv,
                                    rel_f,
                                    &format!("{ctrl_path}/{ck}"),
                                    res_packs,
                                    broken,
                                );
                            }
                        }
                    }
                }
            }
            Value::Array(arr) => {
                for item in arr {
                    walk_ui_textures(item, rel_f, ctrl_path, res_packs, broken);
                }
            }
            _ => {}
        }
    }

    for rp in res_packs {
        let ui_dir = rp.join("ui");
        if !ui_dir.is_dir() {
            continue;
        }
        let defs_file = ui_dir.join("_ui_defs.json");
        if defs_file.is_file() {
            if let Some(arr) = read_json_lenient(&defs_file)
                .and_then(|v| v.get("ui_defs").and_then(|x| x.as_array()).cloned())
            {
                let rel_defs = defs_file
                    .strip_prefix(project_dir)
                    .map(path_to_posix)
                    .unwrap_or_else(|_| defs_file.to_string_lossy().into_owned());
                ui_defs_count += arr.len();
                for entry in arr {
                    if let Some(es) = entry.as_str() {
                        if !rp.join(es).is_file() {
                            broken.push(json!({
                                "category": "ui_defs",
                                "source": rel_defs,
                                "ref": es,
                                "message": format!("_ui_defs.json references missing UI file '{es}'."),
                            }));
                        }
                    }
                }
            }
        }

        let mut ui_files: Vec<PathBuf> = WalkDir::new(&ui_dir)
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
            .filter(|e| {
                e.file_type().is_file()
                    && e.path()
                        .extension()
                        .and_then(|s| s.to_str())
                        .map(|ext| ext.eq_ignore_ascii_case("json"))
                        .unwrap_or(false)
            })
            .map(|e| e.into_path())
            .collect();
        ui_files.sort();

        for f in ui_files {
            let fname = f
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default();
            if fname == "_ui_defs.json" || fname == "netease_editor_template_namespace.json" {
                continue;
            }
            let Some(Value::Object(data)) = read_json_lenient(&f) else {
                continue;
            };
            let rel_f = f
                .strip_prefix(project_dir)
                .map(path_to_posix)
                .unwrap_or_else(|_| f.to_string_lossy().into_owned());
            let stem = f
                .file_stem()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default();
            let ns = data
                .get("namespace")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .unwrap_or(&stem)
                .to_string();
            if !namespaces.contains(&ns) {
                namespaces.push(ns.clone());
            }

            let mut inherits: HashMap<String, String> = HashMap::new();
            for (key, val) in &data {
                if key == "namespace" || !val.is_object() {
                    continue;
                }
                if let Some((child_name, parent_ref)) = key.split_once('@') {
                    if !parent_ref.contains('.') {
                        inherits.insert(child_name.to_string(), parent_ref.to_string());
                    } else if let Some(rest) = parent_ref.strip_prefix(&format!("{ns}.")) {
                        inherits.insert(child_name.to_string(), rest.to_string());
                    }
                }
                let root_t = val.get("type").and_then(|v| v.as_str()).unwrap_or("");
                if matches!(root_t, "screen" | "panel")
                    && key.split('@').next() == Some("main")
                {
                    screens.push(json!({
                        "file": rel_f,
                        "namespace": ns,
                        "screen_def": format!("{ns}.main"),
                        "root_type": root_t,
                    }));
                }
                walk_ui_textures(val, &rel_f, key, res_packs, &mut broken);
            }

            // Cycle detection deduplicated by canonical cycle node set
            let mut keys_sorted: Vec<String> = inherits.keys().cloned().collect();
            keys_sorted.sort();
            let mut reported_cycles: HashSet<BTreeSet<String>> = HashSet::new();
            for start in keys_sorted {
                let mut path_list: Vec<String> = Vec::new();
                let mut path_idx: HashMap<String, usize> = HashMap::new();
                let mut cur: Option<&str> = Some(start.as_str());
                while let Some(c) = cur {
                    if !inherits.contains_key(c) {
                        break;
                    }
                    if let Some(&pos) = path_idx.get(c) {
                        let cycle_nodes: Vec<String> = path_list[pos..].to_vec();
                        let sig: BTreeSet<String> = cycle_nodes.iter().cloned().collect();
                        if reported_cycles.insert(sig) {
                            let mut disp = cycle_nodes.clone();
                            disp.push(cycle_nodes[0].clone());
                            let cycle_str = disp.join(" -> ");
                            broken.push(json!({
                                "category": "ui_circular_inherit",
                                "source": rel_f,
                                "ref": cycle_str,
                                "message": format!("Circular UI control inheritance detected: {cycle_str}."),
                            }));
                        }
                        break;
                    }
                    path_idx.insert(c.to_string(), path_list.len());
                    path_list.push(c.to_string());
                    cur = inherits.get(c).map(|s| s.as_str());
                }
            }
        }
    }

    (
        json!({
            "ui_defs_count": ui_defs_count,
            "screens": screens,
            "namespaces": namespaces,
        }),
        broken,
    )
}

pub fn analyze_project_references(project_dir: &Path) -> Value {
    let packs = find_pack_dirs(project_dir);
    let beh_packs = packs.behavior_packs;
    let res_packs = packs.resource_packs;
    let symbols = collect_resource_symbols(&res_packs);

    let mut broken: Vec<Value> = Vec::new();
    let mut beh_entities: BTreeSet<String> = BTreeSet::new();
    let mut res_entities: BTreeSet<String> = BTreeSet::new();
    let mut custom_items: BTreeSet<String> = BTreeSet::new();
    let mut custom_blocks: BTreeSet<String> = BTreeSet::new();

    for bp in &beh_packs {
        let ent_dir = bp.join("entities");
        if ent_dir.is_dir() {
            for e in WalkDir::new(&ent_dir).into_iter().filter_map(|e| e.ok()) {
                if e.file_type().is_file()
                    && e.path().extension().and_then(|s| s.to_str()) == Some("json")
                {
                    if let Some(id) = read_json_lenient(e.path())
                        .and_then(|v| {
                            v.get("minecraft:entity")
                                .and_then(|e| e.get("description"))
                                .and_then(|d| d.get("identifier"))
                                .and_then(|x| x.as_str())
                                .map(|s| s.to_string())
                        })
                    {
                        beh_entities.insert(id);
                    }
                }
            }
        }
        for idir_name in ["netease_items_beh", "items"] {
            let idir = bp.join(idir_name);
            if idir.is_dir() {
                for e in WalkDir::new(&idir).into_iter().filter_map(|e| e.ok()) {
                    if e.file_type().is_file()
                        && e.path().extension().and_then(|s| s.to_str()) == Some("json")
                    {
                        if let Some(id) = read_json_lenient(e.path()).and_then(|v| {
                            v.get("minecraft:item")
                                .and_then(|e| e.get("description"))
                                .and_then(|d| d.get("identifier"))
                                .and_then(|x| x.as_str())
                                .map(|s| s.to_string())
                        }) {
                            custom_items.insert(id);
                        }
                    }
                }
            }
        }
        for bdir_name in ["netease_blocks", "blocks"] {
            let bdir = bp.join(bdir_name);
            if bdir.is_dir() {
                for e in WalkDir::new(&bdir).into_iter().filter_map(|e| e.ok()) {
                    if e.file_type().is_file()
                        && e.path().extension().and_then(|s| s.to_str()) == Some("json")
                    {
                        if let Some(id) = read_json_lenient(e.path()).and_then(|v| {
                            v.get("minecraft:block")
                                .and_then(|e| e.get("description"))
                                .and_then(|d| d.get("identifier"))
                                .and_then(|x| x.as_str())
                                .map(|s| s.to_string())
                        }) {
                            custom_blocks.insert(id);
                        }
                    }
                }
            }
        }
    }

    for rp in &res_packs {
        // Atlas checks
        for atlas_rel in ["textures/item_texture.json", "textures/terrain_texture.json"] {
            let atlas_path = rp.join(atlas_rel);
            if let Some(tdata) = read_json_lenient(&atlas_path)
                .and_then(|v| v.get("texture_data").and_then(|x| x.as_object()).cloned())
            {
                let src_label = atlas_path
                    .strip_prefix(project_dir)
                    .map(path_to_posix)
                    .unwrap_or_else(|_| atlas_rel.to_string());
                for (key, entry) in tdata {
                    let Some(texs) = entry.get("textures") else {
                        continue;
                    };
                    let mut tex_paths: Vec<String> = Vec::new();
                    match texs {
                        Value::String(s) => tex_paths.push(s.clone()),
                        Value::Array(arr) => {
                            for t in arr {
                                if let Some(s) = t.as_str() {
                                    tex_paths.push(s.to_string());
                                } else if let Some(s) = t.get("path").and_then(|v| v.as_str()) {
                                    tex_paths.push(s.to_string());
                                }
                            }
                        }
                        Value::Object(o) => {
                            if let Some(s) = o.get("path").and_then(|v| v.as_str()) {
                                tex_paths.push(s.to_string());
                            }
                        }
                        _ => {}
                    }
                    for tp in tex_paths {
                        if !tp.is_empty()
                            && !is_likely_vanilla_ref(&tp)
                            && !texture_exists(&tp, &res_packs)
                        {
                            broken.push(json!({
                                "category": "atlas_texture",
                                "source": src_label,
                                "ref": format!("{key} -> {tp}"),
                                "message": format!("Atlas entry '{key}' references missing texture '{tp}'."),
                            }));
                        }
                    }
                }
            }
        }

        // Custom item icons (even when item_texture.json is missing/empty!)
        let res_items_dir = rp.join("netease_items_res");
        if res_items_dir.is_dir() {
            for e in WalkDir::new(&res_items_dir).into_iter().filter_map(|e| e.ok()) {
                if !e.file_type().is_file()
                    || e.path().extension().and_then(|s| s.to_str()) != Some("json")
                {
                    continue;
                }
                let Some(data) = read_json_lenient(e.path()) else {
                    continue;
                };
                let raw_icon = data
                    .get("minecraft:item")
                    .and_then(|i| i.get("components"))
                    .and_then(|c| c.get("minecraft:icon"));
                let icon = match raw_icon {
                    Some(Value::String(s)) => Some(s.as_str()),
                    Some(Value::Object(o)) => o.get("texture").and_then(|v| v.as_str()),
                    _ => None,
                };
                if let Some(ic) = icon.filter(|s| !s.is_empty()) {
                    if !symbols.item_textures.contains(ic)
                        && (ic.contains(':') || !is_likely_vanilla_ref(&format!("textures/items/{ic}")))
                    {
                        let src_label = e
                            .path()
                            .strip_prefix(project_dir)
                            .map(path_to_posix)
                            .unwrap_or_else(|_| e.path().to_string_lossy().into_owned());
                        broken.push(json!({
                            "category": "item_icon",
                            "source": src_label,
                            "ref": ic,
                            "message": format!("Item icon '{ic}' not found in textures/item_texture.json."),
                        }));
                    }
                }
            }
        }

        // Client entities (both entity/ and entities/) & attachables
        for (folder_name, cat_prefix, root_key) in [
            ("entity", "entity", "minecraft:client_entity"),
            ("entities", "entity", "minecraft:client_entity"),
            ("attachables", "attachables", "minecraft:attachable"),
        ] {
            let cdir = rp.join(folder_name);
            if !cdir.is_dir() {
                continue;
            }
            for e in WalkDir::new(&cdir).into_iter().filter_map(|e| e.ok()) {
                if !e.file_type().is_file()
                    || e.path().extension().and_then(|s| s.to_str()) != Some("json")
                {
                    continue;
                }
                let Some(data) = read_json_lenient(e.path()) else {
                    continue;
                };
                let Some(desc) = data
                    .get(root_key)
                    .and_then(|r| r.get("description"))
                    .and_then(|d| d.as_object())
                else {
                    continue;
                };
                let src_label = e
                    .path()
                    .strip_prefix(project_dir)
                    .map(path_to_posix)
                    .unwrap_or_else(|_| e.path().to_string_lossy().into_owned());
                if cat_prefix == "entity" {
                    if let Some(ident) = desc.get("identifier").and_then(|v| v.as_str()) {
                        res_entities.insert(ident.to_string());
                    }
                }

                if let Some(geoms) = desc.get("geometry").and_then(|v| v.as_object()) {
                    for (alias, gid_v) in geoms {
                        if let Some(gid) = gid_v.as_str().filter(|s| !s.is_empty()) {
                            if !is_likely_vanilla_ref(gid) && !symbols.geometries.contains(gid) {
                                broken.push(json!({
                                    "category": format!("{cat_prefix}_geometry"),
                                    "source": src_label,
                                    "ref": format!("{alias}={gid}"),
                                    "message": format!("Missing geometry '{gid}' in resource_pack/models/."),
                                }));
                            }
                        }
                    }
                }

                if let Some(texs) = desc.get("textures").and_then(|v| v.as_object()) {
                    for (alias, tp_v) in texs {
                        if let Some(tp) = tp_v.as_str().filter(|s| !s.is_empty()) {
                            if !is_likely_vanilla_ref(tp) && !texture_exists(tp, &res_packs) {
                                broken.push(json!({
                                    "category": format!("{cat_prefix}_texture"),
                                    "source": src_label,
                                    "ref": format!("{alias}={tp}"),
                                    "message": format!("Missing texture '{tp}' in resource_pack/textures/."),
                                }));
                            }
                        }
                    }
                }

                if let Some(anims) = desc.get("animations").and_then(|v| v.as_object()) {
                    for (alias, aid_v) in anims {
                        if let Some(aid) = aid_v.as_str().filter(|s| !s.is_empty()) {
                            if is_likely_vanilla_ref(aid) {
                                continue;
                            }
                            if aid.starts_with("controller.animation.") {
                                if !symbols.animation_controllers.contains(aid) {
                                    broken.push(json!({
                                        "category": format!("{cat_prefix}_anim_controller"),
                                        "source": src_label,
                                        "ref": format!("{alias}={aid}"),
                                        "message": format!("Missing animation controller '{aid}' in animation_controllers/."),
                                    }));
                                }
                            } else if !symbols.animations.contains(aid) {
                                broken.push(json!({
                                    "category": format!("{cat_prefix}_animation"),
                                    "source": src_label,
                                    "ref": format!("{alias}={aid}"),
                                    "message": format!("Missing animation '{aid}' in animations/."),
                                }));
                            }
                        }
                    }
                }

                if let Some(rcs) = desc.get("render_controllers").and_then(|v| v.as_array()) {
                    for rc in rcs {
                        let rc_id = match rc {
                            Value::String(s) => s.as_str(),
                            Value::Object(o) => o.keys().next().map(|s| s.as_str()).unwrap_or(""),
                            _ => "",
                        };
                        if !rc_id.is_empty()
                            && !is_likely_vanilla_ref(rc_id)
                            && !symbols.render_controllers.contains(rc_id)
                        {
                            broken.push(json!({
                                "category": format!("{cat_prefix}_render_controller"),
                                "source": src_label,
                                "ref": rc_id,
                                "message": format!("Missing render controller '{rc_id}' in render_controllers/."),
                            }));
                        }
                    }
                }
            }
        }
    }

    // Behavior <-> Resource entity pairing
    for eid in &beh_entities {
        if !eid.starts_with("minecraft:") && !res_entities.contains(eid) {
            broken.push(json!({
                "category": "entity_missing_client_def",
                "source": "behavior_pack/entities",
                "ref": eid,
                "message": format!("Custom behavior entity '{eid}' has no matching client_entity JSON in resource_pack/entity/."),
            }));
        }
    }

    let (modmain_systems, modmain_broken) = check_modmain_registrations(&beh_packs, project_dir);
    broken.extend(modmain_broken);

    let (ui_summary, ui_broken) = check_ui_references(&res_packs, project_dir);
    broken.extend(ui_broken);

    json!({
        "ok": broken.is_empty(),
        "broken_ref_count": broken.len(),
        "broken_references": broken,
        "summary": {
            "behavior_entities": beh_entities.into_iter().collect::<Vec<_>>(),
            "client_entities": res_entities.into_iter().collect::<Vec<_>>(),
            "custom_items": custom_items.into_iter().collect::<Vec<_>>(),
            "custom_blocks": custom_blocks.into_iter().collect::<Vec<_>>(),
            "geometries_count": symbols.geometries.len(),
            "animations_count": symbols.animations.len(),
            "animation_controllers_count": symbols.animation_controllers.len(),
            "render_controllers_count": symbols.render_controllers.len(),
            "item_textures_count": symbols.item_textures.len(),
            "terrain_textures_count": symbols.terrain_textures.len(),
            "sound_definitions_count": symbols.sounds.len(),
            "registered_systems": modmain_systems,
            "ui": ui_summary,
        },
    })
}

pub fn search_project_files(
    query: &str,
    project_dir: Option<&Path>,
    scope: &str,
    use_regex: bool,
    case_sensitive: bool,
    file_glob: &str,
    max_matches: usize,
) -> Result<Value, String> {
    if query.is_empty() {
        return Err("query must not be empty".into());
    }
    let pat_str = if use_regex {
        query.to_string()
    } else {
        regex::escape(query)
    };
    let pattern = RegexBuilder::new(&pat_str)
        .case_insensitive(!case_sensitive)
        .build()
        .map_err(|e| format!("Invalid regex pattern: {e}"))?;

    let mut roots: Vec<(&str, PathBuf)> = Vec::new();
    if scope == "editor_res" || scope == "vanilla" {
        let ed_dir = get_default_editor_dir();
        if scope == "editor_res" {
            let res_root = ed_dir.join("Res");
            if res_root.is_dir() {
                roots.push(("editor_res", res_root));
            }
        }
        let vanilla_res = ed_dir
            .join("Game")
            .join("data")
            .join("resource_packs")
            .join("vanilla");
        let vanilla_beh = ed_dir
            .join("Game")
            .join("data")
            .join("behavior_packs")
            .join("vanilla");
        if vanilla_res.is_dir() {
            roots.push(("vanilla_res", vanilla_res));
        }
        if vanilla_beh.is_dir() {
            roots.push(("vanilla_beh", vanilla_beh));
        }
        if roots.is_empty() {
            return Err(format!(
                "No editor template/vanilla directories found under: {}",
                ed_dir.display()
            ));
        }
    } else {
        let Some(pdir) = project_dir else {
            return Err("project_dir is required when scope='project'".into());
        };
        let packs = find_pack_dirs(pdir);
        for p in packs.behavior_packs {
            roots.push(("behavior", p));
        }
        for p in packs.resource_packs {
            roots.push(("resource", p));
        }
    }

    let fast_ascii: Option<Vec<u8>> = if !use_regex && query.is_ascii() {
        Some(if case_sensitive {
            query.as_bytes().to_vec()
        } else {
            query.to_ascii_lowercase().into_bytes()
        })
    } else {
        None
    };

    let mut filename_matches: Vec<Value> = Vec::new();
    let mut content_matches: Vec<Value> = Vec::new();

    for (kind, root) in roots {
        if filename_matches.len() >= max_matches && content_matches.len() >= max_matches {
            break;
        }
        let walker = WalkDir::new(&root)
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
            });

        for entry in walker.filter_map(|e| e.ok()) {
            if filename_matches.len() >= max_matches && content_matches.len() >= max_matches {
                break;
            }
            if !entry.file_type().is_file() {
                continue;
            }
            let path = entry.path();
            let fname = entry.file_name().to_string_lossy();
            if file_glob != "*" && !glob_match(file_glob, &fname) {
                continue;
            }
            if is_excluded_file_name(&fname) || has_ext_in(path, EXCLUDED_PACK_EXTS) {
                continue;
            }
            let base_rel = if scope == "project" {
                project_dir.unwrap_or(&root)
            } else {
                &root
            };
            let rel_str = path
                .strip_prefix(base_rel)
                .map(path_to_posix)
                .unwrap_or_else(|_| fname.into_owned());

            if filename_matches.len() < max_matches && pattern.is_match(&rel_str) {
                filename_matches.push(json!({"kind": kind, "file": rel_str}));
            }

            if has_ext_in(path, BINARY_FILE_EXTS) || content_matches.len() >= max_matches {
                continue;
            }

            let Ok(mut fh) = File::open(path) else {
                continue;
            };
            let mut raw = Vec::new();
            let limit = 2 * 1024 * 1024 + 1;
            if fh.by_ref().take(limit as u64).read_to_end(&mut raw).is_err() {
                continue;
            }
            if raw.len() > 2 * 1024 * 1024 || raw[..raw.len().min(4096)].contains(&0u8) {
                continue;
            }
            if let Some(ref needle) = fast_ascii {
                let found = if case_sensitive {
                    raw.windows(needle.len()).any(|w| w == needle.as_slice())
                } else {
                    raw.windows(needle.len())
                        .any(|w| w.eq_ignore_ascii_case(needle.as_slice()))
                };
                if !found {
                    continue;
                }
            }
            let text = String::from_utf8_lossy(&raw);
            for (idx, line) in text.lines().enumerate() {
                if pattern.is_match(line) {
                    let snippet: String = line.trim().chars().take(220).collect();
                    content_matches.push(json!({
                        "kind": kind,
                        "file": rel_str,
                        "line": idx + 1,
                        "snippet": snippet,
                    }));
                    if content_matches.len() >= max_matches {
                        break;
                    }
                }
            }
        }
    }

    Ok(json!({
        "ok": true,
        "scope": scope,
        "query": query,
        "filename_match_count": filename_matches.len(),
        "content_match_count": content_matches.len(),
        "filename_matches": filename_matches,
        "content_matches": content_matches,
    }))
}
