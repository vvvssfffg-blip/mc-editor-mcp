use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use regex::Regex;
use rustpython_parser::ast::{
    self, Constant, Expr, Ranged, Stmt,
};
use rustpython_parser::lexer::lex;
use rustpython_parser::{Mode, Parse, StringKind, Tok};
use serde_json::{json, Value};
use walkdir::WalkDir;

use crate::util::{path_to_posix, read_json_safe};
use crate::workspace::{find_pack_dirs, is_excluded_dir_name};

const FALLBACK_FORBIDDEN_STDLIB: &[&str] = &[
    "os", "sys", "subprocess", "ctypes", "imp", "importlib", "pathlib", "socket",
    "multiprocessing", "shutil", "tempfile", "urllib", "urllib2", "httplib", "http", "ftplib",
    "smtplib", "ssl", "sqlite3", "pickle", "cPickle", "marshal", "builtins", "__builtin__", "gc",
    "signal", "webbrowser",
];

const PY3_ONLY_SUBMODULES: &[&str] = &[
    "collections.abc",
    "urllib.request",
    "urllib.parse",
    "urllib.error",
    "urllib.response",
    "http.client",
    "http.server",
    "http.cookies",
    "email.policy",
    "email.contentmanager",
    "importlib.util",
    "importlib.machinery",
    "importlib.abc",
    "concurrent.futures",
    "typing",
    "enum",
    "pathlib",
    "statistics",
    "secrets",
    "dataclasses",
    "asyncio",
];

/// Verified ModSDK API dimensionId positional arg indices & keyword names.
const DIM_ARG_POSITIONS: &[(&str, usize, &[&str])] = &[
    ("SetBlockNew", 3, &["dimensionId"]),
    ("GetBlockNew", 1, &["dimensionId"]),
    ("GetTopBlockHeight", 1, &["dimensionId"]),
    ("GetEntitiesInSquareArea", 3, &["dimensionId"]),
    ("CreateEngineEntityByTypeStr", 3, &["dimensionId"]),
    ("CreateEngineEntityByNBT", 3, &["dimensionId"]),
    ("getEntitiesOrBlockFromRay", 0, &["dimensionId", "dim"]),
    ("SetAddArea", 1, &["dimensionId"]),
];

fn coding_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[ \t\x0c]*#.*?coding[:=][ \t]*([-\w.]+)").unwrap())
}

const EMBEDDED_WHITELIST_JSON: &str = include_str!("../assets/python-module-whitelist.json");

fn parse_whitelist_value(data: &Value) -> Option<HashSet<String>> {
    let entries = data.get("entries").and_then(|v| v.as_array())?;
    let names: HashSet<String> = entries
        .iter()
        .filter_map(|e| {
            e.get("normalized_name")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
        })
        .collect();
    if names.is_empty() {
        None
    } else {
        Some(names)
    }
}

fn load_official_whitelist() -> Option<&'static HashSet<String>> {
    static WL: OnceLock<Option<HashSet<String>>> = OnceLock::new();
    WL.get_or_init(|| {
        let mut cands: Vec<PathBuf> = Vec::new();
        if let Ok(exe) = std::env::current_exe() {
            if let Some(dir) = exe.parent() {
                cands.push(dir.join("python-module-whitelist.json"));
            }
            for anc in exe.ancestors().take(6) {
                cands.push(
                    anc.join("modsdk_mcp_server")
                        .join("standard")
                        .join("registry")
                        .join("snapshots")
                        .join("python-module-whitelist.json"),
                );
            }
        }
        for p in cands {
            if let Some(data) = read_json_safe(&p) {
                if let Some(names) = parse_whitelist_value(&data) {
                    return Some(names);
                }
            }
        }
        // Built-in embedded official NetEase 456-module whitelist (portable across any machine!)
        serde_json::from_str::<Value>(EMBEDDED_WHITELIST_JSON)
            .ok()
            .and_then(|data| parse_whitelist_value(&data))
    })
    .as_ref()
}

fn issue(severity: &str, rule: &str, file: &str, message: impl Into<String>, line: Option<usize>) -> Value {
    json!({
        "severity": severity,
        "rule": rule,
        "file": file,
        "line": line,
        "message": message.into(),
    })
}

fn has_valid_utf8_coding_header(lines: &[&str]) -> bool {
    let re = coding_re();
    let check_line = |ln: &str| -> bool {
        if let Some(caps) = re.captures(ln) {
            let enc = caps
                .get(1)
                .map(|m| m.as_str().to_lowercase().replace('_', "-"))
                .unwrap_or_default();
            return enc == "utf-8" || enc == "utf8";
        }
        false
    };
    if lines.is_empty() {
        return false;
    }
    if check_line(lines[0]) {
        return true;
    }
    if lines[0].starts_with("#!") && lines.len() >= 2 && check_line(lines[1]) {
        return true;
    }
    false
}

fn is_module_allowed(
    mod_name: &str,
    local_modules: &HashSet<String>,
    whitelist: Option<&HashSet<String>>,
) -> bool {
    if mod_name.is_empty() {
        return true;
    }
    let top = mod_name.split('.').next().unwrap_or("");
    if local_modules.contains(top) || local_modules.contains(mod_name) {
        return true;
    }
    if PY3_ONLY_SUBMODULES.iter().any(|&s| s == mod_name) {
        return false;
    }
    if let Some(wl) = whitelist {
        return wl.contains(mod_name);
    }
    !FALLBACK_FORBIDDEN_STDLIB.iter().any(|&s| s == top)
}

pub fn discover_local_modules(beh_packs: &[PathBuf]) -> HashSet<String> {
    let mut mods = HashSet::new();
    for bp in beh_packs {
        let Ok(rd) = std::fs::read_dir(bp) else {
            continue;
        };
        for entry in rd.filter_map(|e| e.ok()) {
            let p = entry.path();
            let name = entry.file_name().to_string_lossy().into_owned();
            if p.is_dir() && !is_excluded_dir_name(&name) {
                let has_init = p.join("__init__.py").is_file();
                let has_py = has_init
                    || std::fs::read_dir(&p)
                        .map(|d| {
                            d.filter_map(|e| e.ok()).any(|f| {
                                f.path()
                                    .extension()
                                    .and_then(|s| s.to_str())
                                    .map(|ext| ext.eq_ignore_ascii_case("py"))
                                    .unwrap_or(false)
                            })
                        })
                        .unwrap_or(false);
                if has_py {
                    mods.insert(name);
                }
            } else if p.is_file()
                && p.extension()
                    .and_then(|s| s.to_str())
                    .map(|ext| ext.eq_ignore_ascii_case("py"))
                    .unwrap_or(false)
            {
                if let Some(stem) = p.file_stem().and_then(|s| s.to_str()) {
                    mods.insert(stem.to_string());
                }
            }
        }
    }
    mods
}

fn infer_side_from_pack_rel_path(filename: &str) -> Option<&'static str> {
    let norm = filename.replace('\\', "/");
    let parts: Vec<&str> = norm.split('/').collect();
    let rel_parts = if parts.len() > 1 {
        let first_low = parts[0].to_lowercase();
        if first_low == "behavior_packs" && parts.len() > 2 {
            &parts[2..]
        } else if first_low.starts_with("behavior_pack") {
            &parts[1..]
        } else {
            &parts[..]
        }
    } else {
        &parts[..]
    };
    let rel_low = rel_parts.join("/").to_lowercase();
    let has_srv = rel_low.contains("server");
    let has_cli = rel_low.contains("client");
    if has_srv && !has_cli {
        Some("server")
    } else if has_cli && !has_srv {
        Some("client")
    } else {
        None
    }
}

struct LineIndex {
    starts: Vec<usize>,
}

impl LineIndex {
    fn new(code: &str) -> Self {
        let mut starts = vec![0usize];
        for (i, b) in code.bytes().enumerate() {
            if b == b'\n' {
                starts.push(i + 1);
            }
        }
        Self { starts }
    }

    fn line_of(&self, byte_offset: usize) -> usize {
        match self.starts.binary_search(&byte_offset) {
            Ok(idx) => idx + 1,
            Err(idx) => idx,
        }
    }
}

fn decorator_attr_name(dec: &Expr) -> String {
    let target = match dec {
        Expr::Call(c) => &c.func,
        other => other,
    };
    let mut parts: Vec<String> = Vec::new();
    let mut cur = target;
    loop {
        match cur {
            Expr::Attribute(a) => {
                parts.push(a.attr.to_string());
                cur = &a.value;
            }
            Expr::Name(n) => {
                parts.push(n.id.to_string());
                break;
            }
            _ => break,
        }
    }
    parts.reverse();
    parts.join(".")
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum HookScope {
    None,
    ServerHook,
    ClientHook,
}

struct PyValidator<'a> {
    filename: &'a str,
    line_index: LineIndex,
    local_mods: &'a HashSet<String>,
    whitelist: Option<&'static HashSet<String>>,
    is_modmain_entry: bool,
    has_print_function: bool,
    imported_client: bool,
    imported_server: bool,
    issues: Vec<Value>,
}

impl<'a> PyValidator<'a> {
    fn line_of_range(&self, r: ast::text_size::TextRange) -> usize {
        self.line_index.line_of(usize::from(r.start()))
    }

    fn record_side_import(&mut self, mod_str: &str, scope: HookScope, line: usize) {
        let is_cli = mod_str == "mod.client" || mod_str.starts_with("mod.client.");
        let is_srv = mod_str == "mod.server" || mod_str.starts_with("mod.server.");
        if !is_cli && !is_srv {
            return;
        }
        if self.is_modmain_entry {
            match scope {
                HookScope::ServerHook => {
                    if is_cli {
                        self.issues.push(issue(
                            "error",
                            "MODSDK-CROSS-SIDE",
                            self.filename,
                            format!(
                                "@Mod.InitServer/@Mod.DestroyServer hook imports client module '{mod_str}'"
                            ),
                            Some(line),
                        ));
                    }
                    return;
                }
                HookScope::ClientHook => {
                    if is_srv {
                        self.issues.push(issue(
                            "error",
                            "MODSDK-CROSS-SIDE",
                            self.filename,
                            format!(
                                "@Mod.InitClient/@Mod.DestroyClient hook imports server module '{mod_str}'"
                            ),
                            Some(line),
                        ));
                    }
                    return;
                }
                HookScope::None => {
                    if matches!(
                        mod_str,
                        "mod.server.extraServerApi" | "mod.client.extraClientApi"
                    ) {
                        return;
                    }
                }
            }
        }
        if is_cli {
            self.imported_client = true;
        }
        if is_srv {
            self.imported_server = true;
        }
    }

    fn check_arguments(&mut self, func_name: &str, args: &ast::Arguments, line: usize, scope: HookScope) {
        if !args.kwonlyargs.is_empty() {
            self.issues.push(issue(
                "error",
                "PY27-KWONLY",
                self.filename,
                format!("Keyword-only parameter(s) on '{func_name}' are Python 3 syntax (forbidden in Python 2.7)"),
                Some(line),
            ));
        }
        if !args.posonlyargs.is_empty() {
            self.issues.push(issue(
                "error",
                "PY27-POSONLY",
                self.filename,
                format!("Positional-only parameter(s) on '{func_name}' are Python 3.8+ syntax"),
                Some(line),
            ));
        }
        for awd in args
            .posonlyargs
            .iter()
            .chain(args.args.iter())
            .chain(args.kwonlyargs.iter())
        {
            if awd.def.annotation.is_some() {
                self.issues.push(issue(
                    "error",
                    "PY27-ANNOTATION",
                    self.filename,
                    format!("Argument annotation '{}' is forbidden in Python 2.7", awd.def.arg),
                    Some(line),
                ));
            }
            if let Some(ref def_expr) = awd.default {
                self.visit_expr(def_expr, false, scope);
            }
        }
        if let Some(ref va) = args.vararg {
            if va.annotation.is_some() {
                self.issues.push(issue(
                    "error",
                    "PY27-ANNOTATION",
                    self.filename,
                    format!("Argument annotation '{}' is forbidden in Python 2.7", va.arg),
                    Some(line),
                ));
            }
        }
        if let Some(ref ka) = args.kwarg {
            if ka.annotation.is_some() {
                self.issues.push(issue(
                    "error",
                    "PY27-ANNOTATION",
                    self.filename,
                    format!("Argument annotation '{}' is forbidden in Python 2.7", ka.arg),
                    Some(line),
                ));
            }
        }
    }

    fn visit_stmts(&mut self, stmts: &[Stmt], scope: HookScope) {
        for s in stmts {
            self.visit_stmt(s, scope);
        }
    }

    fn visit_stmt(&mut self, stmt: &Stmt, scope: HookScope) {
        let ln = self.line_of_range(stmt.range());
        match stmt {
            Stmt::FunctionDef(f) => {
                if !f.type_params.is_empty() {
                    self.issues.push(issue(
                        "error",
                        "PY27-TYPE-PARAMS",
                        self.filename,
                        format!("PEP 695 generic type parameters on '{}' are Python 3.12+ syntax", f.name),
                        Some(ln),
                    ));
                }
                if f.returns.is_some() {
                    self.issues.push(issue(
                        "error",
                        "PY27-ANNOTATION",
                        self.filename,
                        format!("Return type annotation on '{}' is forbidden in Python 2.7", f.name),
                        Some(ln),
                    ));
                }
                for d in &f.decorator_list {
                    self.visit_expr(d, false, scope);
                }
                self.check_arguments(f.name.as_str(), &f.args, ln, scope);
                let mut child_scope = scope;
                if self.is_modmain_entry {
                    let decs: Vec<String> = f.decorator_list.iter().map(decorator_attr_name).collect();
                    if decs.iter().any(|n| n.ends_with("InitServer") || n.ends_with("DestroyServer")) {
                        child_scope = HookScope::ServerHook;
                    } else if decs.iter().any(|n| n.ends_with("InitClient") || n.ends_with("DestroyClient")) {
                        child_scope = HookScope::ClientHook;
                    }
                }
                self.visit_stmts(&f.body, child_scope);
            }
            Stmt::AsyncFunctionDef(f) => {
                self.issues.push(issue(
                    "error",
                    "PY27-ASYNC",
                    self.filename,
                    "async/await syntax is forbidden in Python 2.7",
                    Some(ln),
                ));
                for d in &f.decorator_list {
                    self.visit_expr(d, false, scope);
                }
                self.check_arguments(f.name.as_str(), &f.args, ln, scope);
                self.visit_stmts(&f.body, scope);
            }
            Stmt::ClassDef(c) => {
                if !c.keywords.is_empty() {
                    self.issues.push(issue(
                        "error",
                        "PY27-CLASS-KEYWORD",
                        self.filename,
                        format!(
                            "Class '{}' uses Python 3 class keyword arguments (e.g. metaclass=...); use __metaclass__ in Python 2.7",
                            c.name
                        ),
                        Some(ln),
                    ));
                }
                if !c.type_params.is_empty() {
                    self.issues.push(issue(
                        "error",
                        "PY27-TYPE-PARAMS",
                        self.filename,
                        format!(
                            "PEP 695 generic type parameters on class '{}' are Python 3.12+ syntax",
                            c.name
                        ),
                        Some(ln),
                    ));
                }
                for d in &c.decorator_list {
                    self.visit_expr(d, false, scope);
                }
                for b in &c.bases {
                    self.visit_expr(b, false, scope);
                }
                for kw in &c.keywords {
                    self.visit_expr(&kw.value, false, scope);
                }
                self.visit_stmts(&c.body, scope);
            }
            Stmt::Return(r) => {
                if let Some(ref v) = r.value {
                    self.visit_expr(v, false, scope);
                }
            }
            Stmt::Delete(d) => {
                for t in &d.targets {
                    self.visit_expr(t, false, scope);
                }
            }
            Stmt::Assign(a) => {
                for t in &a.targets {
                    self.visit_expr(t, false, scope);
                }
                self.visit_expr(&a.value, false, scope);
            }
            Stmt::TypeAlias(_) => {
                self.issues.push(issue(
                    "error",
                    "PY27-TYPE-ALIAS",
                    self.filename,
                    "'type' alias statement is Python 3.12+ syntax (forbidden in Python 2.7)",
                    Some(ln),
                ));
            }
            Stmt::AugAssign(a) => {
                self.visit_expr(&a.target, false, scope);
                self.visit_expr(&a.value, false, scope);
            }
            Stmt::AnnAssign(a) => {
                self.issues.push(issue(
                    "error",
                    "PY27-ANNOTATION",
                    self.filename,
                    "Variable type annotations are forbidden in Python 2.7",
                    Some(ln),
                ));
                self.visit_expr(&a.target, false, scope);
                if let Some(ref v) = a.value {
                    self.visit_expr(v, false, scope);
                }
            }
            Stmt::For(f) => {
                self.visit_expr(&f.target, false, scope);
                self.visit_expr(&f.iter, false, scope);
                self.visit_stmts(&f.body, scope);
                self.visit_stmts(&f.orelse, scope);
            }
            Stmt::AsyncFor(f) => {
                self.issues.push(issue(
                    "error",
                    "PY27-ASYNC",
                    self.filename,
                    "async/await syntax is forbidden in Python 2.7",
                    Some(ln),
                ));
                self.visit_expr(&f.target, false, scope);
                self.visit_expr(&f.iter, false, scope);
                self.visit_stmts(&f.body, scope);
                self.visit_stmts(&f.orelse, scope);
            }
            Stmt::While(w) => {
                self.visit_expr(&w.test, false, scope);
                self.visit_stmts(&w.body, scope);
                self.visit_stmts(&w.orelse, scope);
            }
            Stmt::If(i) => {
                self.visit_expr(&i.test, false, scope);
                self.visit_stmts(&i.body, scope);
                self.visit_stmts(&i.orelse, scope);
            }
            Stmt::With(w) => {
                for item in &w.items {
                    self.visit_expr(&item.context_expr, false, scope);
                    if let Some(ref ov) = item.optional_vars {
                        self.visit_expr(ov, false, scope);
                    }
                }
                self.visit_stmts(&w.body, scope);
            }
            Stmt::AsyncWith(w) => {
                self.issues.push(issue(
                    "error",
                    "PY27-ASYNC",
                    self.filename,
                    "async/await syntax is forbidden in Python 2.7",
                    Some(ln),
                ));
                for item in &w.items {
                    self.visit_expr(&item.context_expr, false, scope);
                }
                self.visit_stmts(&w.body, scope);
            }
            Stmt::Match(m) => {
                self.issues.push(issue(
                    "error",
                    "PY27-MATCH",
                    self.filename,
                    "'match/case' is Python 3.10+ syntax (forbidden in Python 2.7)",
                    Some(ln),
                ));
                self.visit_expr(&m.subject, false, scope);
                for case in &m.cases {
                    if let Some(ref g) = case.guard {
                        self.visit_expr(g, false, scope);
                    }
                    self.visit_stmts(&case.body, scope);
                }
            }
            Stmt::Raise(r) => {
                if r.cause.is_some() {
                    self.issues.push(issue(
                        "error",
                        "PY27-RAISE-FROM",
                        self.filename,
                        "'raise ... from ...' is Python 3 syntax (forbidden in Python 2.7)",
                        Some(ln),
                    ));
                }
                if let Some(ref e) = r.exc {
                    self.visit_expr(e, false, scope);
                }
                if let Some(ref c) = r.cause {
                    self.visit_expr(c, false, scope);
                }
            }
            Stmt::Try(t) => {
                self.visit_stmts(&t.body, scope);
                for h in &t.handlers {
                    let ast::ExceptHandler::ExceptHandler(eh) = h;
                    if let Some(ref ty) = eh.type_ {
                        self.visit_expr(ty, false, scope);
                    }
                    self.visit_stmts(&eh.body, scope);
                }
                self.visit_stmts(&t.orelse, scope);
                self.visit_stmts(&t.finalbody, scope);
            }
            Stmt::TryStar(t) => {
                self.issues.push(issue(
                    "error",
                    "PY27-EXCEPT-STAR",
                    self.filename,
                    "'except*' is Python 3.11+ syntax (forbidden in Python 2.7)",
                    Some(ln),
                ));
                self.visit_stmts(&t.body, scope);
                for h in &t.handlers {
                    let ast::ExceptHandler::ExceptHandler(eh) = h;
                    self.visit_stmts(&eh.body, scope);
                }
                self.visit_stmts(&t.orelse, scope);
                self.visit_stmts(&t.finalbody, scope);
            }
            Stmt::Assert(a) => {
                self.visit_expr(&a.test, false, scope);
                if let Some(ref msg) = a.msg {
                    self.visit_expr(msg, false, scope);
                }
            }
            Stmt::Import(imp) => {
                for alias in &imp.names {
                    let m = alias.name.as_str();
                    if m == "importlib" || m.starts_with("importlib.") {
                        self.issues.push(issue(
                            "error",
                            "MODSDK-DYNAMIC-IMPORT",
                            self.filename,
                            "Dynamic import via 'importlib' is forbidden",
                            Some(ln),
                        ));
                    } else if !is_module_allowed(m, self.local_mods, self.whitelist) {
                        self.issues.push(issue(
                            "error",
                            "MODSDK-IMPORT-WHITELIST",
                            self.filename,
                            format!("Module '{m}' is not in NetEase ModSDK Python module whitelist"),
                            Some(ln),
                        ));
                    }
                    self.record_side_import(m, scope, ln);
                }
            }
            Stmt::ImportFrom(imp) => {
                let level = imp.level.map(|i| i.to_u32()).unwrap_or(0);
                if level == 0 {
                    let mod_str = imp.module.as_ref().map(|m| m.as_str()).unwrap_or("");
                    if mod_str == "importlib" || mod_str.starts_with("importlib.") {
                        self.issues.push(issue(
                            "error",
                            "MODSDK-DYNAMIC-IMPORT",
                            self.filename,
                            "Dynamic import via 'importlib' is forbidden",
                            Some(ln),
                        ));
                    } else if !mod_str.is_empty()
                        && !is_module_allowed(mod_str, self.local_mods, self.whitelist)
                    {
                        self.issues.push(issue(
                            "error",
                            "MODSDK-IMPORT-WHITELIST",
                            self.filename,
                            format!("Module '{mod_str}' is not in NetEase ModSDK Python module whitelist"),
                            Some(ln),
                        ));
                    }
                    self.record_side_import(mod_str, scope, ln);
                    for alias in &imp.names {
                        let an = alias.name.as_str();
                        if an == "*" {
                            continue;
                        }
                        let full = if mod_str.is_empty() {
                            an.to_string()
                        } else {
                            format!("{mod_str}.{an}")
                        };
                        if full == "importlib" || full.starts_with("importlib.") {
                            self.issues.push(issue(
                                "error",
                                "MODSDK-DYNAMIC-IMPORT",
                                self.filename,
                                "Dynamic import via 'importlib' is forbidden",
                                Some(ln),
                            ));
                        } else if PY3_ONLY_SUBMODULES.iter().any(|&s| s == full) {
                            self.issues.push(issue(
                                "error",
                                "MODSDK-IMPORT-WHITELIST",
                                self.filename,
                                format!("Submodule '{full}' is Python 3-only / not in NetEase ModSDK whitelist"),
                                Some(ln),
                            ));
                        }
                        self.record_side_import(&full, scope, ln);
                    }
                }
            }
            Stmt::Nonlocal(_) => {
                self.issues.push(issue(
                    "error",
                    "PY27-NONLOCAL",
                    self.filename,
                    "'nonlocal' is forbidden in Python 2.7",
                    Some(ln),
                ));
            }
            Stmt::Expr(e) => {
                self.visit_expr(&e.value, false, scope);
            }
            Stmt::Global(_) | Stmt::Pass(_) | Stmt::Break(_) | Stmt::Continue(_) => {}
        }
    }

    fn visit_expr(&mut self, expr: &Expr, in_slice: bool, scope: HookScope) {
        let ln = self.line_of_range(expr.range());
        match expr {
            Expr::JoinedStr(j) => {
                self.issues.push(issue(
                    "error",
                    "PY27-FSTRING",
                    self.filename,
                    "f-string is not supported in Python 2.7",
                    Some(ln),
                ));
                for v in &j.values {
                    self.visit_expr(v, false, scope);
                }
            }
            Expr::FormattedValue(fv) => {
                self.visit_expr(&fv.value, false, scope);
                if let Some(ref fs) = fv.format_spec {
                    self.visit_expr(fs, false, scope);
                }
            }
            Expr::Await(a) => {
                self.issues.push(issue(
                    "error",
                    "PY27-ASYNC",
                    self.filename,
                    "async/await syntax is forbidden in Python 2.7",
                    Some(ln),
                ));
                self.visit_expr(&a.value, false, scope);
            }
            Expr::YieldFrom(yf) => {
                self.issues.push(issue(
                    "error",
                    "PY27-YIELD-FROM",
                    self.filename,
                    "'yield from' is forbidden in Python 2.7",
                    Some(ln),
                ));
                self.visit_expr(&yf.value, false, scope);
            }
            Expr::NamedExpr(ne) => {
                self.issues.push(issue(
                    "error",
                    "PY27-WALRUS",
                    self.filename,
                    "Walrus operator ':=' is forbidden in Python 2.7",
                    Some(ln),
                ));
                self.visit_expr(&ne.target, false, scope);
                self.visit_expr(&ne.value, false, scope);
            }
            Expr::Constant(c) => {
                if matches!(c.value, Constant::Ellipsis) && !in_slice {
                    self.issues.push(issue(
                        "error",
                        "PY27-ELLIPSIS",
                        self.filename,
                        "Ellipsis literal '...' outside slicing is Python 3 syntax (forbidden in Python 2.7)",
                        Some(ln),
                    ));
                }
            }
            Expr::Dict(d) => {
                if d.keys.iter().any(|k| k.is_none()) {
                    self.issues.push(issue(
                        "error",
                        "PY27-DICT-UNPACK",
                        self.filename,
                        "Dict unpacking '{**d}' is Python 3.5+ syntax (forbidden in Python 2.7)",
                        Some(ln),
                    ));
                }
                for k in d.keys.iter().flatten() {
                    self.visit_expr(k, false, scope);
                }
                for v in &d.values {
                    self.visit_expr(v, false, scope);
                }
            }
            Expr::List(l) => {
                if l.elts.iter().any(|e| matches!(e, Expr::Starred(_))) {
                    self.issues.push(issue(
                        "error",
                        "PY27-STAR-UNPACK",
                        self.filename,
                        "Starred unpacking '*x' in literals/targets is Python 3 syntax",
                        Some(ln),
                    ));
                }
                for e in &l.elts {
                    self.visit_expr(e, false, scope);
                }
            }
            Expr::Tuple(t) => {
                if t.elts.iter().any(|e| matches!(e, Expr::Starred(_))) {
                    self.issues.push(issue(
                        "error",
                        "PY27-STAR-UNPACK",
                        self.filename,
                        "Starred unpacking '*x' in literals/targets is Python 3 syntax",
                        Some(ln),
                    ));
                }
                for e in &t.elts {
                    self.visit_expr(e, in_slice, scope);
                }
            }
            Expr::Set(s) => {
                if s.elts.iter().any(|e| matches!(e, Expr::Starred(_))) {
                    self.issues.push(issue(
                        "error",
                        "PY27-STAR-UNPACK",
                        self.filename,
                        "Starred unpacking '*x' in literals/targets is Python 3 syntax",
                        Some(ln),
                    ));
                }
                for e in &s.elts {
                    self.visit_expr(e, false, scope);
                }
            }
            Expr::Call(call) => {
                // PEP 448 multiple or misordered *args / **kwargs unpacking
                let star_idx: Vec<usize> = call
                    .args
                    .iter()
                    .enumerate()
                    .filter_map(|(i, a)| matches!(a, Expr::Starred(_)).then_some(i))
                    .collect();
                let dblstar_idx: Vec<usize> = call
                    .keywords
                    .iter()
                    .enumerate()
                    .filter_map(|(i, kw)| kw.arg.is_none().then_some(i))
                    .collect();
                if star_idx.len() > 1
                    || (star_idx.len() == 1 && star_idx[0] != call.args.len() - 1)
                    || dblstar_idx.len() > 1
                    || (dblstar_idx.len() == 1 && dblstar_idx[0] != call.keywords.len() - 1)
                {
                    self.issues.push(issue(
                        "error",
                        "PY27-CALL-UNPACK",
                        self.filename,
                        "PEP 448 multiple or misordered '*args'/'**kwargs' unpacking in call is Python 3.5+ syntax",
                        Some(ln),
                    ));
                }

                match call.func.as_ref() {
                    Expr::Name(nm) => {
                        let id = nm.id.as_str();
                        if id == "__import__" {
                            self.issues.push(issue(
                                "error",
                                "MODSDK-DYNAMIC-IMPORT",
                                self.filename,
                                "Dynamic '__import__' is forbidden",
                                Some(ln),
                            ));
                        } else if id == "super" && call.args.is_empty() && call.keywords.is_empty() {
                            self.issues.push(issue(
                                "error",
                                "PY27-SUPER-ZERO-ARG",
                                self.filename,
                                "Zero-argument super() is Python 3 syntax; use super(ClassName, self)",
                                Some(ln),
                            ));
                        } else if id == "print"
                            && !call.keywords.is_empty()
                            && !self.has_print_function
                        {
                            self.issues.push(issue(
                                "error",
                                "PY27-PRINT-KWARG",
                                self.filename,
                                "print(..., key=val) requires 'from __future__ import print_function' in Python 2.7",
                                Some(ln),
                            ));
                        }
                    }
                    Expr::Attribute(attr) => {
                        let fname = attr.attr.as_str();
                        if let Some(&(_, pos_idx, kw_names)) =
                            DIM_ARG_POSITIONS.iter().find(|&&(f, _, _)| f == fname)
                        {
                            let mut hardcoded_zero = false;
                            if let Some(arg_node) = call.args.get(pos_idx) {
                                if is_int_zero(arg_node) {
                                    hardcoded_zero = true;
                                }
                            }
                            for kw in &call.keywords {
                                if let Some(ref kname) = kw.arg {
                                    if kw_names.iter().any(|&w| w == kname.as_str())
                                        && is_int_zero(&kw.value)
                                    {
                                        hardcoded_zero = true;
                                    }
                                }
                            }
                            if hardcoded_zero {
                                self.issues.push(issue(
                                    "warning",
                                    "CROSS-DIM-HARDCODE",
                                    self.filename,
                                    format!("Hardcoded dimensionId=0 in {fname}(...); use dynamic CreateDimension(eid).GetEntityDimensionId()."),
                                    Some(ln),
                                ));
                            }
                        }
                    }
                    _ => {}
                }

                self.visit_expr(&call.func, false, scope);
                for a in &call.args {
                    self.visit_expr(a, false, scope);
                }
                for kw in &call.keywords {
                    self.visit_expr(&kw.value, false, scope);
                }
            }
            Expr::Subscript(sub) => {
                if let Expr::Call(c) = sub.value.as_ref() {
                    if let Expr::Attribute(a) = c.func.as_ref() {
                        if a.attr.as_str() == "GetPlayerList" {
                            self.issues.push(issue(
                                "warning",
                                "MP-PLAYERLIST-ZERO",
                                self.filename,
                                "Avoid GetPlayerList()[0] in multiplayer; isolate state per playerId.",
                                Some(ln),
                            ));
                        }
                    }
                }
                self.visit_expr(&sub.value, false, scope);
                self.visit_expr(&sub.slice, true, scope);
            }
            Expr::BoolOp(b) => {
                for v in &b.values {
                    self.visit_expr(v, false, scope);
                }
            }
            Expr::BinOp(b) => {
                self.visit_expr(&b.left, false, scope);
                self.visit_expr(&b.right, false, scope);
            }
            Expr::UnaryOp(u) => self.visit_expr(&u.operand, false, scope),
            Expr::Lambda(l) => {
                self.check_arguments("<lambda>", &l.args, ln, scope);
                self.visit_expr(&l.body, false, scope);
            }
            Expr::IfExp(ie) => {
                self.visit_expr(&ie.test, false, scope);
                self.visit_expr(&ie.body, false, scope);
                self.visit_expr(&ie.orelse, false, scope);
            }
            Expr::ListComp(lc) => {
                self.visit_expr(&lc.elt, false, scope);
                for g in &lc.generators {
                    self.visit_expr(&g.target, false, scope);
                    self.visit_expr(&g.iter, false, scope);
                    for f in &g.ifs {
                        self.visit_expr(f, false, scope);
                    }
                }
            }
            Expr::SetComp(sc) => {
                self.visit_expr(&sc.elt, false, scope);
                for g in &sc.generators {
                    self.visit_expr(&g.target, false, scope);
                    self.visit_expr(&g.iter, false, scope);
                    for f in &g.ifs {
                        self.visit_expr(f, false, scope);
                    }
                }
            }
            Expr::DictComp(dc) => {
                self.visit_expr(&dc.key, false, scope);
                self.visit_expr(&dc.value, false, scope);
                for g in &dc.generators {
                    self.visit_expr(&g.target, false, scope);
                    self.visit_expr(&g.iter, false, scope);
                    for f in &g.ifs {
                        self.visit_expr(f, false, scope);
                    }
                }
            }
            Expr::GeneratorExp(ge) => {
                self.visit_expr(&ge.elt, false, scope);
                for g in &ge.generators {
                    self.visit_expr(&g.target, false, scope);
                    self.visit_expr(&g.iter, false, scope);
                    for f in &g.ifs {
                        self.visit_expr(f, false, scope);
                    }
                }
            }
            Expr::Yield(y) => {
                if let Some(ref v) = y.value {
                    self.visit_expr(v, false, scope);
                }
            }
            Expr::Compare(c) => {
                self.visit_expr(&c.left, false, scope);
                for cmp in &c.comparators {
                    self.visit_expr(cmp, false, scope);
                }
            }
            Expr::Attribute(a) => self.visit_expr(&a.value, false, scope),
            Expr::Starred(s) => self.visit_expr(&s.value, false, scope),
            Expr::Slice(sl) => {
                if let Some(ref l) = sl.lower {
                    self.visit_expr(l, true, scope);
                }
                if let Some(ref u) = sl.upper {
                    self.visit_expr(u, true, scope);
                }
                if let Some(ref st) = sl.step {
                    self.visit_expr(st, true, scope);
                }
            }
            Expr::Name(_) => {}
        }
    }
}

fn is_int_zero(expr: &Expr) -> bool {
    if let Expr::Constant(c) = expr {
        if let Constant::Int(ref bi) = c.value {
            return bi.to_string() == "0";
        }
    }
    false
}

pub fn validate_python_source(
    code_input: &str,
    filename: &str,
    raw_bytes: Option<&[u8]>,
    local_modules: Option<&HashSet<String>>,
) -> Vec<Value> {
    let mut issues: Vec<Value> = Vec::new();
    let empty_local = HashSet::new();
    let local_mods = local_modules.unwrap_or(&empty_local);
    let whitelist = load_official_whitelist();

    let has_bom = raw_bytes
        .map(|b| b.starts_with(&[0xEF, 0xBB, 0xBF]))
        .unwrap_or(false)
        || code_input.starts_with('\u{feff}');
    if has_bom {
        issues.push(issue(
            "error",
            "PY-ENCODING-BOM",
            filename,
            "File must be UTF-8 without BOM",
            Some(1),
        ));
    }
    let code = code_input.strip_prefix('\u{feff}').unwrap_or(code_input);

    let lines: Vec<&str> = code.lines().collect();
    if !has_valid_utf8_coding_header(&lines) {
        issues.push(issue(
            "error",
            "PY-CODING-HEADER",
            filename,
            "Line 1 (or line 2 after #!) must declare a valid UTF-8 coding comment: '# -*- coding: utf-8 -*-'",
            Some(1),
        ));
    }

    let line_index = LineIndex::new(code);

    // Lexer pass: f-strings, u""/ur"", rb"" (allowing br""), numeric underscores (1_000)
    for tok_res in lex(code, Mode::Module) {
        match tok_res {
            Ok((tok, range)) => {
                let start = usize::from(range.start()).min(code.len());
                let end = usize::from(range.end()).min(code.len());
                let raw_tok = &code[start..end];
                let ln = line_index.line_of(start);
                match tok {
                    Tok::String { kind, .. } => {
                        if matches!(kind, StringKind::FString | StringKind::RawFString) {
                            issues.push(issue(
                                "error",
                                "PY27-FSTRING",
                                filename,
                                "f-string is forbidden in Python 2.7 ModSDK",
                                Some(ln),
                            ));
                        } else if matches!(kind, StringKind::Unicode) {
                            issues.push(issue(
                                "error",
                                "PY27-UNICODE-PREFIX",
                                filename,
                                "u\"...\" string prefix is forbidden by NetEase review rules",
                                Some(ln),
                            ));
                        } else if matches!(kind, StringKind::RawBytes) {
                            let prefix: String = raw_tok
                                .chars()
                                .take_while(|c| c.is_ascii_alphabetic())
                                .collect::<String>()
                                .to_lowercase();
                            if let (Some(ri), Some(bi)) = (prefix.find('r'), prefix.find('b')) {
                                if ri < bi {
                                    issues.push(issue(
                                        "error",
                                        "PY27-RB-PREFIX",
                                        filename,
                                        "rb\"...\" byte-raw prefix is Python 3.3+ syntax (use br\"...\" in Python 2.7)",
                                        Some(ln),
                                    ));
                                }
                            }
                        }
                    }
                    Tok::Int { .. } | Tok::Float { .. } => {
                        if raw_tok.contains('_') {
                            issues.push(issue(
                                "error",
                                "PY27-NUM-UNDERSCORE",
                                filename,
                                format!("Numeric literal underscore '{raw_tok}' is Python 3.6+ syntax"),
                                Some(ln),
                            ));
                        }
                    }
                    _ => {}
                }
            }
            Err(lex_err) => {
                let ln = line_index.line_of(usize::from(lex_err.location));
                issues.push(issue(
                    "error",
                    "PY-SYNTAX",
                    filename,
                    format!("Tokenize error: {}", lex_err.error),
                    Some(ln),
                ));
                return issues;
            }
        }
    }

    let suite = match ast::Suite::parse(code, filename) {
        Ok(s) => s,
        Err(parse_err) => {
            let ln = line_index.line_of(usize::from(parse_err.offset));
            issues.push(issue(
                "error",
                "PY-SYNTAX",
                filename,
                format!("Syntax error: {}", parse_err.error),
                Some(ln),
            ));
            return issues;
        }
    };

    let has_print_function = suite.iter().any(|stmt| {
        if let Stmt::ImportFrom(imp) = stmt {
            imp.module.as_ref().map(|m| m.as_str()) == Some("__future__")
                && imp.names.iter().any(|a| a.name.as_str() == "print_function")
        } else {
            false
        }
    });

    let is_modmain_name = Path::new(&filename.replace('\\', "/"))
        .file_name()
        .and_then(|s| s.to_str())
        .map(|s| s.eq_ignore_ascii_case("modmain.py"))
        .unwrap_or(false);
    let is_modmain_entry = is_modmain_name
        && suite.iter().any(|stmt| {
            if let Stmt::ClassDef(c) = stmt {
                c.decorator_list
                    .iter()
                    .any(|d| decorator_attr_name(d).ends_with("Binding"))
            } else {
                false
            }
        });

    let mut validator = PyValidator {
        filename,
        line_index,
        local_mods,
        whitelist,
        is_modmain_entry,
        has_print_function,
        imported_client: false,
        imported_server: false,
        issues,
    };
    validator.visit_stmts(&suite, HookScope::None);

    let inferred_side = infer_side_from_pack_rel_path(filename);
    if validator.imported_client && validator.imported_server {
        validator.issues.push(issue(
            "error",
            "MODSDK-CROSS-SIDE",
            filename,
            "File imports both mod.client.* and mod.server.*",
            None,
        ));
    } else if inferred_side == Some("server") && validator.imported_client {
        validator.issues.push(issue(
            "error",
            "MODSDK-CROSS-SIDE",
            filename,
            "Server-side script imports mod.client.*",
            None,
        ));
    } else if inferred_side == Some("client") && validator.imported_server {
        validator.issues.push(issue(
            "error",
            "MODSDK-CROSS-SIDE",
            filename,
            "Client-side script imports mod.server.*",
            None,
        ));
    }

    validator.issues
}

pub fn validate_json_file(path: &Path, rel_label: &str, resource_packs: &[PathBuf]) -> Vec<Value> {
    let mut issues: Vec<Value> = Vec::new();
    let Ok(raw) = std::fs::read(path) else {
        return issues;
    };
    let text = String::from_utf8_lossy(&raw);
    let rel_lower = rel_label.replace('\\', "/").to_lowercase();
    let is_particle = rel_lower.contains("/particles/") || rel_lower.starts_with("particles/");

    if is_particle {
        for (idx, line) in text.lines().enumerate() {
            if !line.is_ascii() {
                issues.push(issue(
                    "error",
                    "PARTICLE-NON-ASCII",
                    rel_label,
                    "Particle JSON must be pure ASCII (no Chinese or non-ASCII characters).",
                    Some(idx + 1),
                ));
                break;
            }
        }
    }

    let clean_text = text.strip_prefix('\u{feff}').unwrap_or(&text);
    let data: Value = match serde_json::from_str(clean_text) {
        Ok(v) => v,
        Err(e) => {
            issues.push(issue(
                "error",
                "JSON-SYNTAX",
                rel_label,
                format!("Invalid JSON: {e}"),
                Some(e.line()),
            ));
            return issues;
        }
    };

    if is_particle {
        if let Some(tex) = data
            .get("particle_effect")
            .and_then(|v| v.get("description"))
            .and_then(|v| v.get("basic_render_parameters"))
            .and_then(|v| v.get("texture"))
            .and_then(|v| v.as_str())
        {
            if !tex.is_empty() && !resource_packs.is_empty() {
                let tex_norm = tex.replace('\\', "/");
                let tex_norm = tex_norm.trim_start_matches('/');
                let cands: Vec<String> = if tex_norm.ends_with(".png") || tex_norm.ends_with(".tga")
                {
                    vec![tex_norm.to_string()]
                } else {
                    vec![format!("{tex_norm}.png"), format!("{tex_norm}.tga")]
                };
                let found = resource_packs
                    .iter()
                    .any(|rp| cands.iter().any(|c| rp.join(c).is_file()));
                if !found && !tex_norm.contains("textures/particle/particles") {
                    issues.push(issue(
                        "warning",
                        "PARTICLE-TEXTURE-MISSING",
                        rel_label,
                        format!("Particle texture '{tex}' not found inside project resource_pack(s)."),
                        None,
                    ));
                }
            }
        }
    }

    if (rel_lower.contains("/attachables/") || rel_lower.contains("/animations/"))
        && text.contains("query.attack_time")
    {
        issues.push(issue(
            "warning",
            "MOLANG-ATTACK-TIME",
            rel_label,
            "Found 'query.attack_time' which may fail in attachable/animation contexts; consider initialized 'variable.attack_time'.",
            None,
        ));
    }

    if (rel_lower.contains("/entity/") || rel_lower.contains("/entities/"))
        && data.get("minecraft:client_entity").is_some()
        && text.contains("variable.attack_time")
    {
        let init_joined = data
            .get("minecraft:client_entity")
            .and_then(|v| v.get("description"))
            .and_then(|v| v.get("scripts"))
            .and_then(|v| v.get("initialize"))
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|x| x.as_str())
                    .collect::<Vec<_>>()
                    .join(" ")
            })
            .unwrap_or_default();
        if !init_joined.contains("variable.attack_time") {
            issues.push(issue(
                "warning",
                "MOLANG-VAR-ATTACK-TIME-INIT",
                rel_label,
                "Entity references 'variable.attack_time' without initializing it in scripts.initialize ('variable.attack_time = 0.0;').",
                None,
            ));
        }
    }

    issues
}

pub fn validate_lang_file(path: &Path, rel_label: &str) -> Vec<Value> {
    let mut issues = Vec::new();
    let Ok(raw) = std::fs::read(path) else {
        return issues;
    };
    let text = String::from_utf8_lossy(&raw);
    for (idx, line) in text.lines().enumerate() {
        let stripped = line.trim();
        if stripped.is_empty() {
            continue;
        }
        if stripped.starts_with('#') {
            issues.push(issue(
                "error",
                "LANG-COMMENT-FORBIDDEN",
                rel_label,
                ".lang files must not contain '#' comment lines",
                Some(idx + 1),
            ));
        } else if !stripped.contains('=') {
            issues.push(issue(
                "error",
                "LANG-INVALID-LINE",
                rel_label,
                "Non-empty .lang line must follow 'key=value' format",
                Some(idx + 1),
            ));
        }
    }
    issues
}

pub fn validate_project(project_dir: &Path) -> Value {
    let mut issues: Vec<Value> = Vec::new();
    let packs = find_pack_dirs(project_dir);
    let beh_packs = packs.behavior_packs;
    let res_packs = packs.resource_packs;
    let local_modules = discover_local_modules(&beh_packs);

    if beh_packs.is_empty() && res_packs.is_empty() {
        issues.push(issue(
            "error",
            "PACK-MISSING",
            &project_dir.to_string_lossy(),
            "No behavior or resource packs found",
            None,
        ));
    }

    let mut pack_versions: HashMap<String, Value> = HashMap::new();
    let mut seen_uuids: HashMap<String, String> = HashMap::new();
    let mut beh_versions: HashSet<String> = HashSet::new();
    let mut res_versions: HashSet<String> = HashSet::new();

    for (kind, p_list) in [("behavior", &beh_packs), ("resource", &res_packs)] {
        for pd in p_list {
            let mf = if pd.join("manifest.json").is_file() {
                pd.join("manifest.json")
            } else {
                pd.join("pack_manifest.json")
            };
            if !mf.is_file() {
                let pname = pd
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_default();
                issues.push(issue("error", "MANIFEST-MISSING", &pname, "Missing manifest.json", None));
                continue;
            }
            let rel_mf = mf
                .strip_prefix(project_dir)
                .map(path_to_posix)
                .unwrap_or_else(|_| mf.to_string_lossy().into_owned());
            let Some(mdata) = read_json_safe(&mf) else {
                issues.push(issue(
                    "error",
                    "MANIFEST-JSON",
                    &rel_mf,
                    "Invalid manifest JSON",
                    None,
                ));
                continue;
            };
            let header = mdata.get("header");
            let hv = header.and_then(|h| h.get("version"));
            let huuid = header.and_then(|h| h.get("uuid")).and_then(|v| v.as_str());
            if let Some(u_str) = huuid {
                if let Some(prev) = seen_uuids.get(u_str) {
                    issues.push(issue(
                        "error",
                        "MANIFEST-DUPLICATE-UUID",
                        &rel_mf,
                        format!("Duplicate pack UUID '{u_str}' also used by {prev}"),
                        None,
                    ));
                } else {
                    seen_uuids.insert(u_str.to_string(), rel_mf.clone());
                }
            }
            match hv.and_then(|v| v.as_array()) {
                Some(arr) if arr.len() == 3 => {
                    let hv_val = Value::Array(arr.clone());
                    if let Some(u_str) = huuid {
                        pack_versions.insert(u_str.to_string(), hv_val.clone());
                    }
                    let ver_key = hv_val.to_string();
                    if kind == "behavior" {
                        beh_versions.insert(ver_key);
                    } else {
                        res_versions.insert(ver_key);
                    }
                    if let Some(mods) = mdata.get("modules").and_then(|v| v.as_array()) {
                        for m in mods {
                            if let Some(mv) = m.get("version") {
                                if mv != &hv_val {
                                    issues.push(issue(
                                        "error",
                                        "MANIFEST-MODULE-VERSION-MISMATCH",
                                        &rel_mf,
                                        format!("modules[*].version {mv} does not match header.version {hv_val}"),
                                        None,
                                    ));
                                }
                            }
                        }
                    }
                }
                _ => {
                    issues.push(issue(
                        "error",
                        "MANIFEST-VERSION",
                        &rel_mf,
                        "header.version must be [major, minor, patch]",
                        None,
                    ));
                }
            }
            // NetEase Portal Error Code 24 (ResourcePackUnvalid) required pack folder checks
            let rel_pd = pd
                .strip_prefix(project_dir)
                .map(path_to_posix)
                .unwrap_or_else(|_| pd.to_string_lossy().into_owned());
            if kind == "behavior" && !pd.join("entities").is_dir() {
                issues.push(issue(
                    "warning",
                    "NETEASE-PACK-STRUCTURE-ERR24",
                    &rel_pd,
                    "Behavior pack lacks an 'entities/' folder. NetEase Developer Portal upload audit (Error Code 24) requires 'entities/' inside behavior_pack_* even for script/item-only mods (add a minimal non-spawnable placeholder entity JSON).",
                    None,
                ));
            } else if kind == "resource"
                && !pd.join("textures").is_dir()
                && !pd.join("shader").is_dir()
                && !pd.join("shaders").is_dir()
            {
                issues.push(issue(
                    "warning",
                    "NETEASE-PACK-STRUCTURE-ERR24",
                    &rel_pd,
                    "Resource pack lacks a 'textures/' or 'shader/' folder. NetEase Developer Portal upload audit (Error Code 24) requires at least one.",
                    None,
                ));
            }
        }
    }

    if !beh_versions.is_empty() && !res_versions.is_empty() && beh_versions != res_versions {
        issues.push(issue(
            "warning",
            "MANIFEST-DUAL-PACK-VERSION-MISMATCH",
            "manifest.json",
            format!("Behavior pack version(s) {beh_versions:?} differ from resource pack version(s) {res_versions:?}."),
            None,
        ));
    }

    for wf_name in ["world_behavior_packs.json", "world_resource_packs.json"] {
        let wf = project_dir.join(wf_name);
        if wf.is_file() {
            match read_json_safe(&wf) {
                Some(Value::Array(arr)) => {
                    for entry in arr {
                        if let Some(pid) = entry.get("pack_id").and_then(|v| v.as_str()) {
                            if let Some(expected_ver) = pack_versions.get(pid) {
                                if entry.get("version") != Some(expected_ver) {
                                    issues.push(issue(
                                        "error",
                                        "WORLD-PACK-VERSION-MISMATCH",
                                        wf_name,
                                        format!(
                                            "Pack {pid} version {:?} != manifest version {expected_ver}",
                                            entry.get("version")
                                        ),
                                        None,
                                    ));
                                }
                            }
                        }
                    }
                }
                None => {
                    issues.push(issue(
                        "error",
                        "JSON-SYNTAX",
                        wf_name,
                        "Invalid JSON",
                        None,
                    ));
                }
                _ => {}
            }
        }
    }

    let mut files_checked = 0usize;
    let all_packs: Vec<&PathBuf> = beh_packs.iter().chain(res_packs.iter()).collect();
    for pd in all_packs {
        let mut entries: Vec<PathBuf> = WalkDir::new(pd)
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
            .filter(|e| e.file_type().is_file())
            .map(|e| e.into_path())
            .collect();
        entries.sort();

        for f in entries {
            let rel = f
                .strip_prefix(project_dir)
                .map(path_to_posix)
                .unwrap_or_else(|_| f.to_string_lossy().into_owned());
            let ext = f
                .extension()
                .and_then(|s| s.to_str())
                .map(|s| s.to_lowercase())
                .unwrap_or_default();
            match ext.as_str() {
                "py" => {
                    files_checked += 1;
                    if let Ok(raw) = std::fs::read(&f) {
                        let code = String::from_utf8_lossy(&raw);
                        issues.extend(validate_python_source(
                            &code,
                            &rel,
                            Some(&raw),
                            Some(&local_modules),
                        ));
                    }
                }
                "json" => {
                    files_checked += 1;
                    issues.extend(validate_json_file(&f, &rel, &res_packs));
                }
                "lang" => {
                    files_checked += 1;
                    issues.extend(validate_lang_file(&f, &rel));
                }
                _ => {}
            }
        }
    }

    let errors: Vec<Value> = issues
        .iter()
        .filter(|i| i.get("severity").and_then(|v| v.as_str()) == Some("error"))
        .cloned()
        .collect();
    let warnings: Vec<Value> = issues
        .iter()
        .filter(|i| i.get("severity").and_then(|v| v.as_str()) == Some("warning"))
        .cloned()
        .collect();

    json!({
        "ok": errors.is_empty(),
        "blocked": !errors.is_empty(),
        "files_checked": files_checked,
        "error_count": errors.len(),
        "warning_count": warnings.len(),
        "errors": errors,
        "warnings": warnings,
    })
}
