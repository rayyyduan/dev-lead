"""AST layer-direction and microkernel business-term ratchet validators for check-standards.py.

Enforces two architecture guardrails over `core/**/*.py`:
  1. Layer dependency direction (AST): `core/` must NOT import `plugins.*`, `hooks.*`, or `runtime.*`,
     covering static `import`/`from ... import`, relative imports escaping `core/`, multi-alias
     imports, and constant-string dynamic imports (`importlib.import_module` / `__import__`).
  2. Kernel business/tool term ban: `core/` must NOT embed domain-specific or personal-tool terms
     (e.g. `sim-mgr`, `adb`, `hdc`, `flutter`, `cnb.cool`, `wb-wecom`, `lark-cli`), including
     regex-escaped dots (`cnb\\.cool`) and underscore/env-var variants (`WB_WECOM_*`, `_ADB_*`).

Existing pre-refactor violations scheduled for Phases 2/3 are locked behind shrink-only
ratchet tables (`LEGACY_LAYER_VIOLATIONS`, `LEGACY_CORE_BUSINESS_TERMS`):
  - Any new file or new violation fails CI immediately.
  - Existing counts may only shrink toward zero, never grow; lower counts emit a tighten warning.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from standards_git import CheckResult

CORE_SCAN_GLOB = "core/**/*.py"
RUNTIME_SCAN_GLOB = "runtime/**/*.py"
EXCLUDED_PARTS: frozenset[str] = frozenset({"__pycache__", ".git", "node_modules"})

FORBIDDEN_CORE_IMPORT_ROOTS: tuple[str, ...] = (
    "plugins",
    "hooks",
    "runtime",
)
FORBIDDEN_RUNTIME_IMPORT_PREFIXES: tuple[str, ...] = (
    "hooks",
    "plugins.builtin",
    "plugins.harnesses",
)

# Shrink-only ratchet for `core/` -> `plugins|hooks|runtime` imports (ZERO exemptions).
# Any new entry or violation fails CI immediately.
LEGACY_LAYER_VIOLATIONS: dict[str, dict[str, int]] = {}

FORBIDDEN_CORE_BUSINESS_TERMS: tuple[str, ...] = (
    "sim-mgr", "adb", "hdc", "fastboot", "idevice", "simctl", "xcrun",
    "flutter", "xcodebuild", "gradle", "cnb.cool", "wb-wecom", "lark-cli",
    "htalk", "受保护真机", "受保护测试机",
)
FORBIDDEN_RUNTIME_TERMS: tuple[str, ...] = ("htalk",)

# Shrink-only ratchet for domain/tool terms in `core/` (ZERO exemptions).
# Any new domain/personal-tool term in `core/` fails CI immediately.
LEGACY_CORE_BUSINESS_TERMS: dict[str, dict[str, int]] = {}


def _iter_python_files(repo_root: Path, scan_glob: str) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = []
    for path in sorted(repo_root.glob(scan_glob)):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            rel_path = path.relative_to(repo_root)
        except ValueError:
            continue
        if any(part in EXCLUDED_PARTS for part in rel_path.parts):
            continue
        targets.append((rel_path.as_posix(), path))
    targets.sort(key=lambda item: item[0])
    return targets


def _iter_core_python_files(repo_root: Path) -> list[tuple[str, Path]]:
    return _iter_python_files(repo_root, CORE_SCAN_GLOB)


def _iter_runtime_python_files(repo_root: Path) -> list[tuple[str, Path]]:
    return _iter_python_files(repo_root, RUNTIME_SCAN_GLOB)


def _matches_forbidden_prefix(mod_name: str, prefixes: tuple[str, ...]) -> bool:
    clean = str(mod_name or "").strip()
    if not clean:
        return False
    for pref in prefixes:
        if clean == pref or clean.startswith(f"{pref}."):
            return True
    return False


def _extract_forbidden_static_prefix_imports(
    source: str,
    rel_path: str,
    forbidden_prefixes: tuple[str, ...],
) -> tuple[list[tuple[int, str]], str | None]:
    """Detect static `import` / `from ... import` (including escaping relative imports) matching prefixes."""
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        return [], f"{rel_path}: syntax error during AST layer check: {exc}"

    pkg_depth = max(1, len(Path(rel_path).parts) - 1)
    hits: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _matches_forbidden_prefix(alias.name, forbidden_prefixes):
                    hits.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                for alias in node.names:
                    full = f"{node.module}.{alias.name}"
                    if _matches_forbidden_prefix(node.module, forbidden_prefixes) or _matches_forbidden_prefix(full, forbidden_prefixes):
                        hits.append((node.lineno, full))
            elif node.level > pkg_depth:
                if node.module:
                    for alias in node.names:
                        full = f"{node.module}.{alias.name}"
                        if _matches_forbidden_prefix(node.module, forbidden_prefixes) or _matches_forbidden_prefix(full, forbidden_prefixes):
                            hits.append((node.lineno, full))
                else:
                    for alias in node.names:
                        if _matches_forbidden_prefix(alias.name, forbidden_prefixes):
                            hits.append((node.lineno, alias.name))

    hits.sort(key=lambda item: (item[0], item[1]))
    return hits, None


def _collect_path_tokens(node: ast.AST | None, env_tokens: dict[str, set[str]]) -> set[str]:
    """Extract constant string/path tokens referenced by an AST expression (with single-hop var resolution)."""
    if node is None:
        return set()
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {seg for seg in re.split(r"[/\\]+", node.value.strip()) if seg}
    if isinstance(node, ast.Name):
        return set(env_tokens.get(node.id, ()))
    if isinstance(node, ast.JoinedStr):
        out: set[str] = set()
        for val in node.values:
            out.update(_collect_path_tokens(val, env_tokens))
        return out
    if isinstance(node, ast.FormattedValue):
        return _collect_path_tokens(node.value, env_tokens)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
        return _collect_path_tokens(node.left, env_tokens) | _collect_path_tokens(node.right, env_tokens)
    if isinstance(node, ast.Call):
        out: set[str] = set()
        for arg in node.args:
            out.update(_collect_path_tokens(arg, env_tokens))
        for kw in node.keywords:
            out.update(_collect_path_tokens(kw.value, env_tokens))
        return out
    return set()


def _extract_dynamic_import_arg(call: ast.Call) -> str | None:
    fn = call.func
    is_dynamic = (
        (isinstance(fn, ast.Name) and fn.id in ("__import__", "import_module", "run_module"))
        or (isinstance(fn, ast.Attribute) and fn.attr in ("import_module", "run_module"))
    )
    if not is_dynamic:
        return None
    arg_node: ast.AST | None = call.args[0] if call.args else None
    if arg_node is None:
        for kw in call.keywords:
            if kw.arg in ("name", "mod_name"):
                arg_node = kw.value
                break
    if isinstance(arg_node, ast.Constant) and isinstance(arg_node.value, str):
        return arg_node.value.strip()
    return None


def _extract_path_loader_target(
    call: ast.Call,
    env_tokens: dict[str, set[str]],
    forbidden_set: set[str],
) -> str | None:
    """Detect `spec_from_file_location` / `SourceFileLoader` / `runpy.run_path` targeting forbidden roots."""
    fn = call.func
    fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
    if fn_name not in ("spec_from_file_location", "SourceFileLoader", "run_path"):
        return None
    path_node: ast.AST | None = None
    if fn_name == "run_path":
        path_node = call.args[0] if call.args else None
        kw_names = ("path_name",)
    else:
        path_node = call.args[1] if len(call.args) >= 2 else None
        kw_names = ("location", "path")
    if path_node is None:
        for kw in call.keywords:
            if kw.arg in kw_names:
                path_node = kw.value
                break
    tokens = _collect_path_tokens(path_node, env_tokens)
    for root in sorted(forbidden_set):
        if root in tokens:
            return f"{fn_name}({root})"
    return None


def _extract_forbidden_imports(
    source: str,
    rel_path: str,
    forbidden_roots: tuple[str, ...],
) -> tuple[list[tuple[int, str]], str | None]:
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        return [], f"{rel_path}: syntax error during AST layer check: {exc}"

    forbidden_set = set(forbidden_roots)
    # Collect simple constant/path variable bindings so indirect `spec_from_file_location(name, _VAR)` is caught.
    env_tokens: dict[str, set[str]] = {}
    for _pass in range(2):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                toks = _collect_path_tokens(node.value, env_tokens)
                if toks:
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            env_tokens.setdefault(tgt.id, set()).update(toks)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                toks = _collect_path_tokens(node.value, env_tokens)
                if toks:
                    env_tokens.setdefault(node.target.id, set()).update(toks)

    # Package depth below repo root: `core/foo.py` -> 1 (`from ..x` escapes `core/`);
    # `core/sub/foo.py` -> 2 (`from ..x` stays in `core/`, `from ...x` escapes `core/`).
    pkg_depth = max(1, len(Path(rel_path).parts) - 1)
    hits: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top in forbidden_set:
                    hits.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                if top in forbidden_set:
                    for alias in node.names:
                        hits.append((node.lineno, f"{node.module}.{alias.name}"))
            elif node.level > pkg_depth:
                if node.module:
                    top = node.module.split(".", 1)[0]
                    if top in forbidden_set:
                        for alias in node.names:
                            hits.append((node.lineno, f"{node.module}.{alias.name}"))
                else:
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        if top in forbidden_set:
                            hits.append((node.lineno, alias.name))
        elif isinstance(node, ast.Call):
            dyn_target = _extract_dynamic_import_arg(node)
            if dyn_target:
                if dyn_target.startswith("."):
                    stripped = dyn_target.lstrip(".")
                    rel_level = len(dyn_target) - len(stripped)
                    if rel_level > pkg_depth and stripped and stripped.split(".", 1)[0] in forbidden_set:
                        hits.append((node.lineno, stripped))
                elif dyn_target.split(".", 1)[0] in forbidden_set:
                    hits.append((node.lineno, dyn_target))
                continue
            path_hit = _extract_path_loader_target(node, env_tokens, forbidden_set)
            if path_hit:
                hits.append((node.lineno, path_hit))

    hits.sort(key=lambda item: (item[0], item[1]))
    return hits, None


def _emit_tighten_warnings(
    result: CheckResult,
    rel_path: str,
    allowed_map: dict[str, int] | None,
    actual_counts: dict[str, int],
    label: str,
) -> None:
    if not allowed_map:
        return
    for key, ceiling in sorted(allowed_map.items()):
        actual = actual_counts.get(key, 0)
        if actual < ceiling:
            result.warnings.append(
                f"{rel_path}: legacy {label} ratchet for `{key}` can be tightened from {ceiling} to {actual}"
            )


def check_layer_dependencies(
    repo_root: Path,
    *,
    forbidden_roots: tuple[str, ...] = FORBIDDEN_CORE_IMPORT_ROOTS,
    forbidden_runtime_prefixes: tuple[str, ...] = FORBIDDEN_RUNTIME_IMPORT_PREFIXES,
    legacy_violations: dict[str, dict[str, int]] | None = None,
) -> CheckResult:
    """Verify `core/**/*.py` forbids `plugins|hooks|runtime` and `runtime/**/*.py` forbids static `hooks|plugins.builtin|plugins.harnesses`."""
    result = CheckResult(name="layer-deps")
    effective_legacy = LEGACY_LAYER_VIOLATIONS if legacy_violations is None else legacy_violations
    targets = _iter_core_python_files(repo_root)
    runtime_targets = _iter_runtime_python_files(repo_root)
    seen_files = {rel for rel, _ in targets}

    legacy_files_checked = 0
    for rel_path, abs_path in targets:
        try:
            source = abs_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            result.errors.append(f"{rel_path}: failed to read file for AST layer check: {exc}")
            continue

        hits, parse_err = _extract_forbidden_imports(source, rel_path, forbidden_roots)
        if parse_err:
            result.errors.append(parse_err)
            continue

        allowed_map = effective_legacy.get(rel_path)
        if allowed_map is not None:
            legacy_files_checked += 1

        counts: dict[str, int] = {}
        first_line: dict[str, int] = {}
        for lineno, mod_name in hits:
            counts[mod_name] = counts.get(mod_name, 0) + 1
            first_line.setdefault(mod_name, lineno)

        _emit_tighten_warnings(result, rel_path, allowed_map, counts, "layer-deps")

        for mod_name, count in sorted(counts.items()):
            ceiling = (allowed_map or {}).get(mod_name, 0)
            if count > ceiling:
                lineno = first_line[mod_name]
                if ceiling == 0:
                    result.errors.append(
                        f"{rel_path}:{lineno}: forbidden core import `{mod_name}` "
                        f"(Layer 1 `core/` must not import {', '.join(forbidden_roots)})"
                    )
                else:
                    result.errors.append(
                        f"{rel_path}:{lineno}: forbidden core import `{mod_name}` count {count} "
                        f"exceeds legacy ratchet baseline {ceiling} (+{count - ceiling}); "
                        "legacy violations are shrink-only"
                    )

    for rel_path, abs_path in runtime_targets:
        try:
            source = abs_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            result.errors.append(f"{rel_path}: failed to read file for runtime AST layer check: {exc}")
            continue

        rt_hits, rt_parse_err = _extract_forbidden_static_prefix_imports(source, rel_path, forbidden_runtime_prefixes)
        if rt_parse_err:
            result.errors.append(rt_parse_err)
            continue
        for lineno, mod_name in rt_hits:
            result.errors.append(
                f"{rel_path}:{lineno}: forbidden static runtime import `{mod_name}` "
                f"(Layer 2 `runtime/` must not statically import {', '.join(forbidden_runtime_prefixes)})"
            )

    for legacy_rel in sorted(effective_legacy):
        if legacy_rel not in seen_files:
            result.warnings.append(
                f"{legacy_rel}: stale legacy layer-deps ratchet entry (file no longer exists)"
            )

    if result.ok:
        result.detail = (
            f"{len(targets)} core + {len(runtime_targets)} runtime file(s) AST-checked "
            f"(core forbids: {', '.join(forbidden_roots)}; runtime forbids static: {', '.join(forbidden_runtime_prefixes)}; "
            f"{legacy_files_checked} legacy ratchet entry/entries intact)"
        )
    return result


def _compile_term_patterns(terms: tuple[str, ...]) -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in terms:
        term = raw.strip()
        if not term:
            continue
        is_ascii = all(ord(ch) < 128 for ch in term)
        if is_ascii:
            # Allow regex-escaped dots (`cnb\.cool`) and hyphen/underscore variants (`WB_WECOM`).
            parts: list[str] = []
            for ch in term:
                if ch == ".":
                    parts.append(r"\\?\.")
                elif ch == "-":
                    parts.append(r"[-_]")
                else:
                    parts.append(re.escape(ch))
            body = "".join(parts)
            suffix = r"[A-Za-z0-9_]*" if term.lower() == "idevice" else r"(?![A-Za-z0-9])"
            pat = re.compile(rf"(?<![A-Za-z0-9]){body}{suffix}", re.IGNORECASE)
        else:
            pat = re.compile(re.escape(term))
        compiled.append((term.lower(), pat))
    return compiled


def check_core_business_terms(
    repo_root: Path,
    *,
    forbidden_terms: tuple[str, ...] = FORBIDDEN_CORE_BUSINESS_TERMS,
    forbidden_runtime_terms: tuple[str, ...] = FORBIDDEN_RUNTIME_TERMS,
    legacy_terms: dict[str, dict[str, int]] | None = None,
) -> CheckResult:
    """Verify `core/**/*.py` stays free of domain/tool terms and `runtime/**/*.py` stays free of `forbidden_runtime_terms`."""
    result = CheckResult(name="core-terms")
    effective_legacy = LEGACY_CORE_BUSINESS_TERMS if legacy_terms is None else legacy_terms
    patterns = _compile_term_patterns(forbidden_terms)
    runtime_patterns = _compile_term_patterns(forbidden_runtime_terms)
    targets = _iter_core_python_files(repo_root)
    runtime_targets = _iter_runtime_python_files(repo_root)
    seen_files = {rel for rel, _ in targets}

    legacy_files_checked = 0
    for rel_path, abs_path in targets:
        try:
            text = abs_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            result.errors.append(f"{rel_path}: failed to read file for core-terms check: {exc}")
            continue
        allowed_map = effective_legacy.get(rel_path)
        if allowed_map is not None:
            legacy_files_checked += 1
        counts: dict[str, int] = {}
        first_line: dict[str, int] = {}
        for lineno, line in enumerate(text.splitlines(), 1):
            for term_key, pat in patterns:
                matches = pat.findall(line)
                if matches:
                    counts[term_key] = counts.get(term_key, 0) + len(matches)
                    first_line.setdefault(term_key, lineno)
        _emit_tighten_warnings(result, rel_path, allowed_map, counts, "core-terms")
        for term_key, count in sorted(counts.items()):
            ceiling = (allowed_map or {}).get(term_key, 0)
            if count > ceiling:
                lineno = first_line[term_key]
                if ceiling == 0:
                    result.errors.append(
                        f"{rel_path}:{lineno}: forbidden business/tool term `{term_key}` in `core/` "
                        f"({count} occurrence(s)); move domain/tool rules into `plugins/`"
                    )
                else:
                    result.errors.append(
                        f"{rel_path}:{lineno}: business/tool term `{term_key}` count {count} "
                        f"exceeds legacy ratchet baseline {ceiling} (+{count - ceiling}); legacy terms are shrink-only"
                    )

    for rel_path, abs_path in runtime_targets:
        try:
            text = abs_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            result.errors.append(f"{rel_path}: failed to read file for runtime-terms check: {exc}")
            continue
        rt_counts: dict[str, int] = {}
        rt_first_line: dict[str, int] = {}
        for lineno, line in enumerate(text.splitlines(), 1):
            for term_key, pat in runtime_patterns:
                matches = pat.findall(line)
                if matches:
                    rt_counts[term_key] = rt_counts.get(term_key, 0) + len(matches)
                    rt_first_line.setdefault(term_key, lineno)
        for term_key, count in sorted(rt_counts.items()):
            result.errors.append(
                f"{rel_path}:{rt_first_line[term_key]}: forbidden term `{term_key}` in `runtime/` ({count} occurrence(s))"
            )

    for legacy_rel in sorted(effective_legacy):
        if legacy_rel not in seen_files:
            result.warnings.append(f"{legacy_rel}: stale legacy core-terms ratchet entry (file no longer exists)")

    if result.ok:
        result.detail = (
            f"{len(targets)} core + {len(runtime_targets)} runtime file(s) scanned against "
            f"{len(patterns)} core / {len(runtime_patterns)} runtime forbidden term(s) "
            f"({legacy_files_checked} legacy ratchet entry/entries intact)"
        )
    return result


__all__ = [
    "CORE_SCAN_GLOB", "FORBIDDEN_CORE_BUSINESS_TERMS", "FORBIDDEN_CORE_IMPORT_ROOTS",
    "FORBIDDEN_RUNTIME_IMPORT_PREFIXES", "FORBIDDEN_RUNTIME_TERMS", "LEGACY_CORE_BUSINESS_TERMS",
    "LEGACY_LAYER_VIOLATIONS", "RUNTIME_SCAN_GLOB", "check_core_business_terms", "check_layer_dependencies",
]
