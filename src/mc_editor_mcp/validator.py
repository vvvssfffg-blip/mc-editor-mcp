"""
NetEase Minecraft ModSDK & Submission Rule Validator.

Fixes applied (cross-checked against official modsdk-mcp-server & 456-module whitelist):
- Complete Python 2.7 AST + tokenizer checks: match/case, kwonlyargs, posonlyargs, dict ** unpack,
  starred unpack, raise ... from ..., 0-arg super(), rb/br prefixes, numeric underscores (1_000),
  f-strings, u""/ur"" prefixes, type annotations, async/await, nonlocal, yield from, walrus :=
- Official 456-item NetEase Python module whitelist enforcement (loaded from workspace snapshot with
  accurate fallback — allows io & threading, blocks os/sys/subprocess/ctypes/imp/pathlib/etc.),
  automatically allowing project-local modules under behavior_pack_*
- Exact PEP 263 coding header validation (allows #!/usr/bin/env python on line 1 + coding comment on line 2,
  rejects non-comment fake lines)
- Side inference uses ONLY path inside behavior_pack_* (never parent folder names)
- Exact dimensionId parameter positions for SetBlockNew (index 3), GetBlockNew/GetTopBlockHeight (index 1),
  GetEntitiesInSquareArea/CreateEngineEntityByTypeStr (index 3), getEntitiesOrBlockFromRay (index 0),
  SetAddArea (index 1), plus keyword arg dimensionId=0
- EXCLUDED_PACK_DIRS matched against pack-relative path parts (never parent ancestor folders)
- Duplicate manifest UUID detection, dual-pack version sync check, and variable.attack_time init check
"""

from __future__ import annotations

import ast
import io
import json
import re
import tokenize
from functools import lru_cache
from pathlib import Path
from typing import Any

from .workspace import EXCLUDED_PACK_DIRS, find_pack_dirs

CODING_RE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")

# Fallback forbidden stdlib modules when the 456-item snapshot JSON is unavailable
_FALLBACK_FORBIDDEN_STDLIB = {
    "os", "sys", "subprocess", "ctypes", "imp", "importlib", "pathlib",
    "socket", "multiprocessing", "shutil", "tempfile", "urllib", "urllib2",
    "httplib", "http", "ftplib", "smtplib", "ssl", "sqlite3", "pickle",
    "cPickle", "marshal", "builtins", "__builtin__", "gc", "signal", "webbrowser",
}

# Python 3-only stdlib submodules that fail with ImportError on Python 2.7 even if top-level pkg exists
_PY3_ONLY_SUBMODULES = {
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
}

# Verified ModSDK API dimensionId positional arg indices (from modsdk-mcp-server)
_DIM_ARG_POSITIONS: dict[str, tuple[int, tuple[str, ...]]] = {
    "SetBlockNew": (3, ("dimensionId",)),
    "GetBlockNew": (1, ("dimensionId",)),
    "GetTopBlockHeight": (1, ("dimensionId",)),
    "GetEntitiesInSquareArea": (3, ("dimensionId",)),
    "CreateEngineEntityByTypeStr": (3, ("dimensionId",)),
    "CreateEngineEntityByNBT": (3, ("dimensionId",)),
    "getEntitiesOrBlockFromRay": (0, ("dimensionId", "dim")),
    "SetAddArea": (1, ("dimensionId",)),
}


@lru_cache(maxsize=1)
def _load_official_whitelist() -> frozenset[str] | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        repo_root / "rust" / "assets" / "python-module-whitelist.json",
        Path(__file__).resolve().parents[3]
        / "modsdk_mcp_server"
        / "standard"
        / "registry"
        / "snapshots"
        / "python-module-whitelist.json",
    ]
    for p in candidates:
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                entries = data.get("entries", [])
                names = {
                    str(e["normalized_name"])
                    for e in entries
                    if isinstance(e, dict) and e.get("normalized_name")
                }
                if names:
                    return frozenset(names)
            except Exception:
                continue
    return None


def _issue(severity: str, rule: str, file: str, message: str, line: int | None = None) -> dict[str, Any]:
    return {
        "severity": severity,
        "rule": rule,
        "file": file,
        "line": line,
        "message": message,
    }


def _has_valid_utf8_coding_header(lines: list[str]) -> bool:
    if not lines:
        return False
    m0 = CODING_RE.match(lines[0])
    if m0 and m0.group(1).lower().replace("_", "-") in ("utf-8", "utf8"):
        return True
    # PEP 263: allow shebang on line 1 and coding comment on line 2
    if lines[0].startswith("#!") and len(lines) >= 2:
        m1 = CODING_RE.match(lines[1])
        if m1 and m1.group(1).lower().replace("_", "-") in ("utf-8", "utf8"):
            return True
    return False


def _is_module_allowed(mod_name: str, local_modules: set[str], whitelist: frozenset[str] | None) -> bool:
    if not mod_name:
        return True
    top = mod_name.split(".")[0]
    if top in local_modules or mod_name in local_modules:
        return True
    if mod_name in _PY3_ONLY_SUBMODULES:
        return False
    # Exact NetEase whitelist check ([PY-IMPORT-002]): no parent-package wildcard pass-through!
    if whitelist is not None:
        return mod_name in whitelist
    return top not in _FALLBACK_FORBIDDEN_STDLIB


def _discover_local_modules(beh_packs: list[Path]) -> set[str]:
    mods: set[str] = set()
    for bp in beh_packs:
        for child in bp.iterdir():
            if child.is_dir() and child.name.lower() not in EXCLUDED_PACK_DIRS:
                if (child / "__init__.py").is_file() or any(child.glob("*.py")):
                    mods.add(child.name)
            elif child.is_file() and child.suffix == ".py":
                mods.add(child.stem)
    return mods


def _decorator_attr_name(dec: ast.AST) -> str:
    """Return dotted name of a decorator expression like @Mod.Binding(...) -> 'Mod.Binding'."""
    target = dec.func if isinstance(dec, ast.Call) else dec
    parts: list[str] = []
    cur: ast.AST | None = target
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


def _analyze_modmain_entry(tree: ast.AST, filename: str) -> tuple[bool, set[int], set[int]]:
    """
    Detect standard NetEase dual-side modMain.py (@Mod.Binding) and collect AST node IDs
    of imports inside @Mod.InitServer/@Mod.DestroyServer and @Mod.InitClient/@Mod.DestroyClient hooks.
    """
    is_modmain_name = Path(filename.replace("\\", "/")).name.lower() == "modmain.py"
    if not is_modmain_name:
        return False, set(), set()

    has_binding = False
    srv_hook_ids: set[int] = set()
    cli_hook_ids: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            if any(_decorator_attr_name(d).endswith("Binding") for d in node.decorator_list):
                has_binding = True
                for item in node.body:
                    if isinstance(item, ast.FunctionDef):
                        dec_names = [_decorator_attr_name(d) for d in item.decorator_list]
                        is_srv = any(n.endswith(("InitServer", "DestroyServer")) for n in dec_names)
                        is_cli = any(n.endswith(("InitClient", "DestroyClient")) for n in dec_names)
                        if is_srv:
                            for sub in ast.walk(item):
                                srv_hook_ids.add(id(sub))
                        if is_cli:
                            for sub in ast.walk(item):
                                cli_hook_ids.add(id(sub))
    return has_binding, srv_hook_ids, cli_hook_ids


def _infer_side_from_pack_rel_path(filename: str) -> str | None:
    """Infer client/server side ONLY from path inside the behavior pack (never ancestor dirs)."""
    norm = filename.replace("\\", "/")
    parts = norm.split("/")
    # Strip leading pack folder if present (e.g. behavior_pack_xxx/...)
    if len(parts) > 1 and (
        parts[0].lower().startswith("behavior_pack")
        or parts[0].lower() == "behavior_packs"
    ):
        rel_parts = parts[2:] if parts[0].lower() == "behavior_packs" and len(parts) > 2 else parts[1:]
    else:
        rel_parts = parts
    rel_low = "/".join(rel_parts).lower()
    has_srv = "server" in rel_low
    has_cli = "client" in rel_low
    if has_srv and not has_cli:
        return "server"
    if has_cli and not has_srv:
        return "client"
    return None


def validate_python_source(
    code: str,
    filename: str = "script.py",
    raw_bytes: bytes | None = None,
    local_modules: set[str] | None = None,
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    local_mods = local_modules or set()
    whitelist = _load_official_whitelist()

    has_bom = (raw_bytes is not None and raw_bytes.startswith(b"\xef\xbb\xbf")) or code.startswith("\ufeff")
    if has_bom:
        issues.append(_issue("error", "PY-ENCODING-BOM", filename, "File must be UTF-8 without BOM", 1))
        if code.startswith("\ufeff"):
            code = code[1:]

    lines = code.splitlines()
    if not _has_valid_utf8_coding_header(lines):
        issues.append(
            _issue(
                "error",
                "PY-CODING-HEADER",
                filename,
                "Line 1 (or line 2 after #!) must declare a valid UTF-8 coding comment: '# -*- coding: utf-8 -*-'",
                1,
            )
        )

    # Tokenizer checks: f-strings, u/U/ur/ru prefixes, rb"" byte-raw prefix (Python 2.7 allows br""), numeric underscores
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(code).readline))
        for tok in tokens:
            if tok.type == tokenize.STRING:
                m = re.match(r'^([a-zA-Z]+)["\']', tok.string)
                if m:
                    prefix = m.group(1).lower()
                    if "f" in prefix:
                        issues.append(
                            _issue("error", "PY27-FSTRING", filename, "f-string is forbidden in Python 2.7 ModSDK", tok.start[0])
                        )
                    if "u" in prefix:
                        issues.append(
                            _issue("error", "PY27-UNICODE-PREFIX", filename, "u\"...\" string prefix is forbidden by NetEase review rules", tok.start[0])
                        )
                    if "b" in prefix and "r" in prefix and prefix.index("r") < prefix.index("b"):
                        issues.append(
                            _issue("error", "PY27-RB-PREFIX", filename, "rb\"...\" byte-raw prefix is Python 3.3+ syntax (use br\"...\" in Python 2.7)", tok.start[0])
                        )
            elif tok.type == tokenize.NUMBER and "_" in tok.string:
                issues.append(
                    _issue("error", "PY27-NUM-UNDERSCORE", filename, f"Numeric literal underscore '{tok.string}' is Python 3.6+ syntax", tok.start[0])
                )
    except tokenize.TokenError as exc:
        issues.append(_issue("error", "PY-SYNTAX", filename, f"Tokenize error: {exc}"))
        return issues

    try:
        tree = ast.parse(code, filename=filename)
    except SyntaxError as exc:
        issues.append(_issue("error", "PY-SYNTAX", filename, f"Syntax error: {exc.msg}", exc.lineno))
        return issues

    inferred_side = _infer_side_from_pack_rel_path(filename)
    is_modmain_entry, srv_hook_ids, cli_hook_ids = _analyze_modmain_entry(tree, filename)
    imported_client = False
    imported_server = False

    def _record_side_import(mod_str: str, ast_node: ast.AST) -> None:
        nonlocal imported_client, imported_server
        is_cli_mod = mod_str == "mod.client" or mod_str.startswith("mod.client.")
        is_srv_mod = mod_str == "mod.server" or mod_str.startswith("mod.server.")
        if not is_cli_mod and not is_srv_mod:
            return
        if is_modmain_entry:
            nid = id(ast_node)
            if nid in srv_hook_ids:
                if is_cli_mod:
                    issues.append(
                        _issue(
                            "error",
                            "MODSDK-CROSS-SIDE",
                            filename,
                            f"@Mod.InitServer/@Mod.DestroyServer hook imports client module '{mod_str}'",
                            getattr(ast_node, "lineno", None),
                        )
                    )
                return
            if nid in cli_hook_ids:
                if is_srv_mod:
                    issues.append(
                        _issue(
                            "error",
                            "MODSDK-CROSS-SIDE",
                            filename,
                            f"@Mod.InitClient/@Mod.DestroyClient hook imports server module '{mod_str}'",
                            getattr(ast_node, "lineno", None),
                        )
                    )
                return
            # Official NetEase modMain.py (@Mod.Binding) template allows top-level extraServerApi + extraClientApi
            if mod_str in ("mod.server.extraServerApi", "mod.client.extraClientApi"):
                return
        if is_cli_mod:
            imported_client = True
        if is_srv_mod:
            imported_server = True

    has_print_function = any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and any(a.name == "print_function" for a in stmt.names)
        for stmt in tree.body
    )

    # Collect Ellipsis constants legitimately used inside subscript slices (e.g. arr[...])
    slice_ellipsis_ids: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Subscript):
            for sub in ast.walk(n.slice):
                if isinstance(sub, ast.Constant) and sub.value is Ellipsis:
                    slice_ellipsis_ids.add(id(sub))

    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            issues.append(_issue("error", "PY27-FSTRING", filename, "f-string is not supported in Python 2.7", getattr(node, "lineno", None)))
        elif isinstance(node, (ast.AsyncFunctionDef, ast.AsyncFor, ast.AsyncWith, ast.Await)):
            issues.append(_issue("error", "PY27-ASYNC", filename, "async/await syntax is forbidden in Python 2.7", getattr(node, "lineno", None)))
        elif isinstance(node, ast.Nonlocal):
            issues.append(_issue("error", "PY27-NONLOCAL", filename, "'nonlocal' is forbidden in Python 2.7", getattr(node, "lineno", None)))
        elif isinstance(node, ast.YieldFrom):
            issues.append(_issue("error", "PY27-YIELD-FROM", filename, "'yield from' is forbidden in Python 2.7", getattr(node, "lineno", None)))
        elif isinstance(node, ast.NamedExpr):
            issues.append(_issue("error", "PY27-WALRUS", filename, "Walrus operator ':=' is forbidden in Python 2.7", getattr(node, "lineno", None)))
        elif hasattr(ast, "Match") and isinstance(node, ast.Match):
            issues.append(_issue("error", "PY27-MATCH", filename, "'match/case' is Python 3.10+ syntax (forbidden in Python 2.7)", getattr(node, "lineno", None)))
        elif hasattr(ast, "TryStar") and isinstance(node, ast.TryStar):
            issues.append(_issue("error", "PY27-EXCEPT-STAR", filename, "'except*' is Python 3.11+ syntax (forbidden in Python 2.7)", getattr(node, "lineno", None)))
        elif hasattr(ast, "TypeAlias") and isinstance(node, ast.TypeAlias):
            issues.append(_issue("error", "PY27-TYPE-ALIAS", filename, "'type' alias statement is Python 3.12+ syntax (forbidden in Python 2.7)", getattr(node, "lineno", None)))
        elif isinstance(node, ast.Constant) and node.value is Ellipsis and id(node) not in slice_ellipsis_ids:
            issues.append(_issue("error", "PY27-ELLIPSIS", filename, "Ellipsis literal '...' outside slicing is Python 3 syntax (forbidden in Python 2.7)", getattr(node, "lineno", None)))
        elif isinstance(node, ast.AnnAssign):
            issues.append(_issue("error", "PY27-ANNOTATION", filename, "Variable type annotations are forbidden in Python 2.7", getattr(node, "lineno", None)))
        elif isinstance(node, ast.Raise) and node.cause is not None:
            issues.append(_issue("error", "PY27-RAISE-FROM", filename, "'raise ... from ...' is Python 3 syntax (forbidden in Python 2.7)", getattr(node, "lineno", None)))
        elif isinstance(node, ast.Dict) and any(k is None for k in node.keys):
            issues.append(_issue("error", "PY27-DICT-UNPACK", filename, "Dict unpacking '{**d}' is Python 3.5+ syntax (forbidden in Python 2.7)", getattr(node, "lineno", None)))
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            if any(isinstance(elt, ast.Starred) for elt in node.elts):
                issues.append(_issue("error", "PY27-STAR-UNPACK", filename, "Starred unpacking '*x' in literals/targets is Python 3 syntax", getattr(node, "lineno", None)))
        elif isinstance(node, ast.ClassDef):
            if node.keywords:
                issues.append(_issue("error", "PY27-CLASS-KEYWORD", filename, f"Class '{node.name}' uses Python 3 class keyword arguments (e.g. metaclass=...); use __metaclass__ in Python 2.7", node.lineno))
            if getattr(node, "type_params", None):
                issues.append(_issue("error", "PY27-TYPE-PARAMS", filename, f"PEP 695 generic type parameters on class '{node.name}' are Python 3.12+ syntax", node.lineno))
        elif isinstance(node, ast.FunctionDef):
            if getattr(node, "type_params", None):
                issues.append(_issue("error", "PY27-TYPE-PARAMS", filename, f"PEP 695 generic type parameters on '{node.name}' are Python 3.12+ syntax", node.lineno))
            if node.returns is not None:
                issues.append(_issue("error", "PY27-ANNOTATION", filename, f"Return type annotation on '{node.name}' is forbidden in Python 2.7", node.lineno))
            if node.args.kwonlyargs:
                issues.append(_issue("error", "PY27-KWONLY", filename, f"Keyword-only parameter(s) on '{node.name}' are Python 3 syntax (forbidden in Python 2.7)", node.lineno))
            if getattr(node.args, "posonlyargs", None):
                issues.append(_issue("error", "PY27-POSONLY", filename, f"Positional-only parameter(s) on '{node.name}' are Python 3.8+ syntax", node.lineno))
            all_args = (
                list(node.args.args)
                + list(node.args.kwonlyargs)
                + list(getattr(node.args, "posonlyargs", []))
                + ([node.args.vararg] if node.args.vararg else [])
                + ([node.args.kwarg] if node.args.kwarg else [])
            )
            for arg in all_args:
                if arg and arg.annotation is not None:
                    issues.append(_issue("error", "PY27-ANNOTATION", filename, f"Argument annotation '{arg.arg}' is forbidden in Python 2.7", node.lineno))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name
                if mod == "importlib" or mod.startswith("importlib."):
                    issues.append(_issue("error", "MODSDK-DYNAMIC-IMPORT", filename, "Dynamic import via 'importlib' is forbidden", node.lineno))
                elif not _is_module_allowed(mod, local_mods, whitelist):
                    issues.append(_issue("error", "MODSDK-IMPORT-WHITELIST", filename, f"Module '{mod}' is not in NetEase ModSDK Python module whitelist", node.lineno))
                _record_side_import(mod, node)
        elif isinstance(node, ast.ImportFrom):
            # Relative imports (level > 0) are project-local
            if node.level == 0:
                mod = node.module or ""
                if mod == "importlib" or mod.startswith("importlib."):
                    issues.append(_issue("error", "MODSDK-DYNAMIC-IMPORT", filename, "Dynamic import via 'importlib' is forbidden", node.lineno))
                elif mod and not _is_module_allowed(mod, local_mods, whitelist):
                    issues.append(_issue("error", "MODSDK-IMPORT-WHITELIST", filename, f"Module '{mod}' is not in NetEase ModSDK Python module whitelist", node.lineno))
                _record_side_import(mod, node)
                # Inspect combined 'mod.alias' to catch 'from mod import client' & 'from collections import abc'
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    full = f"{mod}.{alias.name}" if mod else alias.name
                    if full == "importlib" or full.startswith("importlib."):
                        issues.append(_issue("error", "MODSDK-DYNAMIC-IMPORT", filename, "Dynamic import via 'importlib' is forbidden", node.lineno))
                    elif full in _PY3_ONLY_SUBMODULES:
                        issues.append(_issue("error", "MODSDK-IMPORT-WHITELIST", filename, f"Submodule '{full}' is Python 3-only / not in NetEase ModSDK whitelist", node.lineno))
                    _record_side_import(full, node)
        elif isinstance(node, ast.Call):
            # PEP 448 multiple *args / **kwargs unpackings or positional after *args / kw after **kwargs
            star_indices = [i for i, a in enumerate(node.args) if isinstance(a, ast.Starred)]
            dblstar_indices = [i for i, kw in enumerate(node.keywords) if kw.arg is None]
            if (
                len(star_indices) > 1
                or (len(star_indices) == 1 and star_indices[0] != len(node.args) - 1)
                or len(dblstar_indices) > 1
                or (len(dblstar_indices) == 1 and dblstar_indices[0] != len(node.keywords) - 1)
            ):
                issues.append(_issue("error", "PY27-CALL-UNPACK", filename, "PEP 448 multiple or misordered '*args'/'**kwargs' unpacking in call is Python 3.5+ syntax", node.lineno))

            if isinstance(node.func, ast.Name):
                if node.func.id == "__import__":
                    issues.append(_issue("error", "MODSDK-DYNAMIC-IMPORT", filename, "Dynamic '__import__' is forbidden", node.lineno))
                elif node.func.id == "super" and len(node.args) == 0 and len(node.keywords) == 0:
                    issues.append(_issue("error", "PY27-SUPER-ZERO-ARG", filename, "Zero-argument super() is Python 3 syntax; use super(ClassName, self)", node.lineno))
                elif node.func.id == "print" and node.keywords and not has_print_function:
                    issues.append(_issue("error", "PY27-PRINT-KWARG", filename, "print(..., key=val) requires 'from __future__ import print_function' in Python 2.7", node.lineno))
            elif isinstance(node.func, ast.Attribute):
                fname = node.func.attr
                if fname in _DIM_ARG_POSITIONS:
                    pos_idx, kw_names = _DIM_ARG_POSITIONS[fname]
                    hardcoded_zero = False
                    if len(node.args) > pos_idx:
                        arg_node = node.args[pos_idx]
                        if isinstance(arg_node, ast.Constant) and type(arg_node.value) is int and arg_node.value == 0:
                            hardcoded_zero = True
                    for kw in node.keywords:
                        if kw.arg in kw_names and isinstance(kw.value, ast.Constant) and type(kw.value.value) is int and kw.value.value == 0:
                            hardcoded_zero = True
                    if hardcoded_zero:
                        issues.append(
                            _issue(
                                "warning",
                                "CROSS-DIM-HARDCODE",
                                filename,
                                f"Hardcoded dimensionId=0 in {fname}(...); use dynamic CreateDimension(eid).GetEntityDimensionId().",
                                node.lineno,
                            )
                        )
        elif isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "GetPlayerList":
                issues.append(
                    _issue("warning", "MP-PLAYERLIST-ZERO", filename, "Avoid GetPlayerList()[0] in multiplayer; isolate state per playerId.", node.lineno)
                )

    if imported_client and imported_server:
        issues.append(_issue("error", "MODSDK-CROSS-SIDE", filename, "File imports both mod.client.* and mod.server.*"))
    elif inferred_side == "server" and imported_client:
        issues.append(_issue("error", "MODSDK-CROSS-SIDE", filename, "Server-side script imports mod.client.*"))
    elif inferred_side == "client" and imported_server:
        issues.append(_issue("error", "MODSDK-CROSS-SIDE", filename, "Client-side script imports mod.server.*"))

    return issues


def validate_json_file(path: Path, rel_label: str, resource_packs: list[Path]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")

    rel_lower = rel_label.replace("\\", "/").lower()
    is_particle = "/particles/" in rel_lower or rel_lower.startswith("particles/")

    if is_particle:
        for idx, line in enumerate(text.splitlines(), start=1):
            if any(ord(ch) > 127 for ch in line):
                issues.append(
                    _issue(
                        "error",
                        "PARTICLE-NON-ASCII",
                        rel_label,
                        "Particle JSON must be pure ASCII (no Chinese or non-ASCII characters).",
                        idx,
                    )
                )
                break

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        issues.append(
            _issue("error", "JSON-SYNTAX", rel_label, f"Invalid JSON: {exc.msg}", exc.lineno)
        )
        return issues

    if is_particle and isinstance(data, dict):
        tex = (
            data.get("particle_effect", {})
            .get("description", {})
            .get("basic_render_parameters", {})
            .get("texture")
        )
        if isinstance(tex, str) and tex and resource_packs:
            tex_norm = tex.replace("\\", "/").lstrip("/")
            tex_candidates = [tex_norm] if tex_norm.endswith((".png", ".tga")) else [tex_norm + ".png", tex_norm + ".tga"]
            found = any((rp / c).is_file() for rp in resource_packs for c in tex_candidates)
            if not found and "textures/particle/particles" not in tex_norm:
                issues.append(
                    _issue(
                        "warning",
                        "PARTICLE-TEXTURE-MISSING",
                        rel_label,
                        f"Particle texture '{tex}' not found inside project resource_pack(s).",
                    )
                )

    if "/attachables/" in rel_lower or "/animations/" in rel_lower:
        if "query.attack_time" in text:
            issues.append(
                _issue(
                    "warning",
                    "MOLANG-ATTACK-TIME",
                    rel_label,
                    "Found 'query.attack_time' which may fail in attachable/animation contexts; consider initialized 'variable.attack_time'.",
                )
            )

    # Check client entity JSONs (both /entity/ and /entities/) using variable.attack_time declare it in scripts.initialize
    if ("/entity/" in rel_lower or "/entities/" in rel_lower) and isinstance(data, dict) and "minecraft:client_entity" in data:
        desc = data["minecraft:client_entity"].get("description", {})
        if "variable.attack_time" in text and isinstance(desc, dict):
            init_list = desc.get("scripts", {}).get("initialize", [])
            init_joined = " ".join(str(x) for x in init_list) if isinstance(init_list, list) else ""
            if "variable.attack_time" not in init_joined:
                issues.append(
                    _issue(
                        "warning",
                        "MOLANG-VAR-ATTACK-TIME-INIT",
                        rel_label,
                        "Entity references 'variable.attack_time' without initializing it in scripts.initialize ('variable.attack_time = 0.0;').",
                    )
                )

    return issues


def validate_lang_file(path: Path, rel_label: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            issues.append(_issue("error", "LANG-COMMENT-FORBIDDEN", rel_label, ".lang files must not contain '#' comment lines", idx))
        elif "=" not in stripped:
            issues.append(_issue("error", "LANG-INVALID-LINE", rel_label, "Non-empty .lang line must follow 'key=value' format", idx))
    return issues


def validate_project(project_dir: Path) -> dict[str, Any]:
    """Run full NetEase ModSDK & submission pre-flight audit on a project."""
    issues: list[dict[str, Any]] = []
    packs = find_pack_dirs(project_dir)
    beh_packs = packs["behavior_packs"]
    res_packs = packs["resource_packs"]
    all_packs = beh_packs + res_packs
    local_modules = _discover_local_modules(beh_packs)

    if not all_packs:
        issues.append(_issue("error", "PACK-MISSING", str(project_dir), "No behavior or resource packs found"))

    pack_versions: dict[str, list[int]] = {}
    seen_uuids: dict[str, str] = {}
    beh_versions: list[tuple[str, list[int]]] = []
    res_versions: list[tuple[str, list[int]]] = []

    for kind, p_list in (("behavior", beh_packs), ("resource", res_packs)):
        for pd in p_list:
            mf = pd / "manifest.json"
            if not mf.is_file():
                mf = pd / "pack_manifest.json"
            if not mf.is_file():
                issues.append(_issue("error", "MANIFEST-MISSING", pd.name, "Missing manifest.json"))
                continue
            rel_mf = mf.relative_to(project_dir).as_posix()
            try:
                mdata = json.loads(mf.read_text(encoding="utf-8-sig"))
            except Exception as exc:
                issues.append(_issue("error", "MANIFEST-JSON", rel_mf, f"Invalid manifest JSON: {exc}"))
                continue
            hv = mdata.get("header", {}).get("version")
            huuid = mdata.get("header", {}).get("uuid")
            if huuid:
                u_str = str(huuid)
                if u_str in seen_uuids:
                    issues.append(
                        _issue("error", "MANIFEST-DUPLICATE-UUID", rel_mf, f"Duplicate pack UUID '{u_str}' also used by {seen_uuids[u_str]}")
                    )
                else:
                    seen_uuids[u_str] = rel_mf

            if not isinstance(hv, list) or len(hv) != 3:
                issues.append(_issue("error", "MANIFEST-VERSION", rel_mf, "header.version must be [major, minor, patch]"))
            else:
                if huuid:
                    pack_versions[str(huuid)] = hv
                (beh_versions if kind == "behavior" else res_versions).append((rel_mf, hv))
                for mod in mdata.get("modules", []):
                    if isinstance(mod, dict) and mod.get("version") != hv:
                        issues.append(
                            _issue(
                                "error",
                                "MANIFEST-MODULE-VERSION-MISMATCH",
                                rel_mf,
                                f"modules[*].version {mod.get('version')} does not match header.version {hv}",
                            )
                        )
            # NetEase Portal Error Code 24 (ResourcePackUnvalid) required pack folder checks
            rel_pd = pd.relative_to(project_dir).as_posix()
            if kind == "behavior" and not (pd / "entities").is_dir():
                issues.append(
                    _issue(
                        "warning",
                        "NETEASE-PACK-STRUCTURE-ERR24",
                        rel_pd,
                        "Behavior pack lacks an 'entities/' folder. NetEase Developer Portal upload audit (Error Code 24) requires 'entities/' inside behavior_pack_* even for script/item-only mods (add a minimal non-spawnable placeholder entity JSON).",
                    )
                )
            elif kind == "resource" and not any((pd / sub).is_dir() for sub in ("textures", "shader", "shaders")):
                issues.append(
                    _issue(
                        "warning",
                        "NETEASE-PACK-STRUCTURE-ERR24",
                        rel_pd,
                        "Resource pack lacks a 'textures/' or 'shader/' folder. NetEase Developer Portal upload audit (Error Code 24) requires at least one.",
                    )
                )

    # Dual-pack version synchronization check
    if beh_versions and res_versions:
        bv_set = {tuple(v) for _, v in beh_versions}
        rv_set = {tuple(v) for _, v in res_versions}
        if bv_set != rv_set:
            issues.append(
                _issue(
                    "warning",
                    "MANIFEST-DUAL-PACK-VERSION-MISMATCH",
                    "manifest.json",
                    f"Behavior pack version(s) {sorted(bv_set)} differ from resource pack version(s) {sorted(rv_set)}.",
                )
            )

    for wf_name in ("world_behavior_packs.json", "world_resource_packs.json"):
        wf = project_dir / wf_name
        if wf.is_file():
            try:
                wdata = json.loads(wf.read_text(encoding="utf-8-sig"))
                if isinstance(wdata, list):
                    for entry in wdata:
                        if isinstance(entry, dict):
                            pid = str(entry.get("pack_id", ""))
                            if pid in pack_versions and entry.get("version") != pack_versions[pid]:
                                issues.append(
                                    _issue(
                                        "error",
                                        "WORLD-PACK-VERSION-MISMATCH",
                                        wf_name,
                                        f"Pack {pid} version {entry.get('version')} != manifest version {pack_versions[pid]}",
                                    )
                                )
            except Exception as exc:
                issues.append(_issue("error", "JSON-SYNTAX", wf_name, f"Invalid JSON: {exc}"))

    files_checked = 0
    for pd in all_packs:
        for f in sorted(pd.rglob("*")):
            if not f.is_file():
                continue
            rel_pack_parts = f.relative_to(pd).parts
            if any(part.lower() in EXCLUDED_PACK_DIRS for part in rel_pack_parts):
                continue
            rel = f.relative_to(project_dir).as_posix()
            ext = f.suffix.lower()
            if ext == ".py":
                files_checked += 1
                raw = f.read_bytes()
                issues.extend(
                    validate_python_source(
                        raw.decode("utf-8", errors="replace"),
                        rel,
                        raw_bytes=raw,
                        local_modules=local_modules,
                    )
                )
            elif ext == ".json":
                files_checked += 1
                issues.extend(validate_json_file(f, rel, res_packs))
            elif ext == ".lang":
                files_checked += 1
                issues.extend(validate_lang_file(f, rel))

    errors = [i for i in issues if i["severity"] == "error"]
    warnings = [i for i in issues if i["severity"] == "warning"]
    return {
        "ok": len(errors) == 0,
        "blocked": len(errors) > 0,
        "files_checked": files_checked,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }
