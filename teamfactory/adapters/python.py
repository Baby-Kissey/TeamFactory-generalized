"""PythonAdapter: the Python implementation of LanguageAdapter.

The corpus is 100% Python today, so this is the only adapter. The functions below
were previously inlined in ``stages/stage2_ast/stage.py`` (the scanner) and
``stages/agent2_stage3/stage.py`` (the layout/inference helpers); they are moved
here verbatim so behavior is unchanged and there is now a single home for them.
They stay as module-level functions *and* are exposed as adapter methods so the
existing call sites can keep importing the names while new code can go through the
adapter seam.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from teamfactory import config
from teamfactory.adapters.base import LanguageAdapter, TestReport

# The AST scanner. Standalone and stdlib-only so it can be shipped to a container
# and run with a bare ``python3``. Moved verbatim from stage2_ast; unchanged.
SCANNER_CODE = r'''
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any


IGNORED_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".venv", "venv", "env", "build", "dist", "node_modules",
}


def rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def is_test_file(path: Path, root: Path) -> bool:
    r = path.relative_to(root)
    parts = set(r.parts)
    name = path.name
    return "tests" in parts or "test" in parts or name.startswith("test_") or name.endswith("_test.py") or name == "tests.py"


def is_test_artifact_path(path: Path, root: Path) -> bool:
    r = path.relative_to(root)
    for part in r.parts:
        lowered = part.lower()
        stem = lowered.rsplit(".", 1)[0]
        tokens = [token for token in stem.replace("_", "-").split("-") if token]
        if lowered in {"tests", "test", "testing", "conftest.py", "tests.py"}:
            return True
        if lowered.startswith("test_") or lowered.endswith("_test.py"):
            return True
        if any(token in {"test", "tests", "testing"} for token in tokens):
            return True
    return False


def unparse(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def dotted_call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted_call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return dotted_call_name(node.func)
    return unparse(node)


def format_arg(arg: ast.arg, default: ast.AST | None = None) -> str:
    text = arg.arg
    if arg.annotation is not None:
        text += f": {unparse(arg.annotation)}"
    if default is not None:
        text += f" = {unparse(default)}"
    return text


def signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = node.args
    parts: list[str] = []
    positional = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    for index, arg in enumerate(positional):
        if index == len(args.posonlyargs) and args.posonlyargs:
            parts.append("/")
        parts.append(format_arg(arg, defaults[index]))
    if args.vararg:
        parts.append("*" + format_arg(args.vararg))
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        parts.append(format_arg(arg, default))
    if args.kwarg:
        parts.append("**" + format_arg(args.kwarg))
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    ret = f" -> {unparse(node.returns)}" if node.returns else ""
    return f"{prefix} {node.name}({', '.join(parts)}){ret}"


def return_hints(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, Any]:
    samples: list[str] = []
    has_value = False
    has_bare = False
    for child in ast.walk(node):
        if isinstance(child, ast.Return):
            if child.value is None:
                has_bare = True
            else:
                has_value = True
                expr = unparse(child.value)
                if expr and expr not in samples:
                    samples.append(expr[:200])
    return {
        "annotation": unparse(node.returns),
        "has_value_return": has_value,
        "has_bare_return": has_bare,
        "samples": samples[:12],
    }


def raises(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    found: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Raise):
            value = unparse(child.exc)
            if value and value not in found:
                found.append(value[:200])
    return found[:30]


def calls(node: ast.AST) -> list[str]:
    found: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = dotted_call_name(child.func)
            if name and name not in found:
                found.append(name[:200])
    return found[:80]


def function_record(node: ast.FunctionDef | ast.AsyncFunctionDef, module: str, owner: str = "") -> dict[str, Any]:
    return {
        "name": node.name,
        "qualname": f"{owner}.{node.name}" if owner else node.name,
        "module": module,
        "lineno": node.lineno,
        "end_lineno": getattr(node, "end_lineno", None),
        "signature": signature(node),
        "docstring": ast.get_docstring(node) or "",
        "return_hints": return_hints(node),
        "raises": raises(node),
        "calls": calls(node),
        "decorators": [unparse(item) for item in node.decorator_list],
        "is_async": isinstance(node, ast.AsyncFunctionDef),
    }


def class_record(node: ast.ClassDef, module: str) -> dict[str, Any]:
    methods: list[dict[str, Any]] = []
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and not child.name.startswith("_"):
            methods.append(function_record(child, module, owner=node.name))
    return {
        "name": node.name,
        "qualname": node.name,
        "module": module,
        "lineno": node.lineno,
        "end_lineno": getattr(node, "end_lineno", None),
        "bases": [unparse(base) for base in node.bases],
        "decorators": [unparse(item) for item in node.decorator_list],
        "docstring": ast.get_docstring(node) or "",
        "methods": methods,
        "calls": calls(node),
    }


def project_tree(root: Path, include_tests: bool = True) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    truncated = False
    for path in sorted(root.rglob("*")):
        r = path.relative_to(root)
        if any(part in IGNORED_DIRS for part in r.parts):
            continue
        if not include_tests and is_test_artifact_path(path, root):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append({
            "path": r.as_posix(),
            "type": "dir" if path.is_dir() else "file",
            "bytes": 0 if path.is_dir() else stat.st_size,
        })
        if len(entries) >= 5000:
            truncated = True
            break
    return {"entries": entries, "entry_count": len(entries), "truncated": truncated}


def scan(root: Path) -> dict[str, Any]:
    public_classes: list[dict[str, Any]] = []
    public_functions: list[dict[str, Any]] = []
    python_files: list[str] = []
    test_case_count = 0
    parse_errors: list[dict[str, str]] = []
    for path in sorted(root.rglob("*.py")):
        r = path.relative_to(root)
        if any(part in IGNORED_DIRS for part in r.parts):
            continue
        module = r.with_suffix("").as_posix().replace("/", ".")
        python_files.append(r.as_posix())
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
        except SyntaxError as exc:
            parse_errors.append({"path": r.as_posix(), "error": str(exc)})
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                if not node.name.startswith("_"):
                    public_classes.append(class_record(node, module))
                if is_test_file(path, root):
                    for child in node.body:
                        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test"):
                            test_case_count += 1
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("_"):
                    public_functions.append(function_record(node, module))
                if is_test_file(path, root) and node.name.startswith("test"):
                    test_case_count += 1
    impl_tree = project_tree(root, include_tests=False)
    implementation_python_files = [
        entry["path"]
        for entry in impl_tree["entries"]
        if entry.get("type") == "file" and str(entry.get("path", "")).endswith(".py")
    ]
    return {
        "schema_version": "teamfactory.stage2_ast_payload.v1",
        "repo_root": str(root),
        "project_tree": project_tree(root),
        "implementation_tree": impl_tree,
        "implementation_python_files": implementation_python_files,
        "python_files": python_files,
        "public_classes": public_classes,
        "public_functions": public_functions,
        "test_case_count": test_case_count,
        "parse_errors": parse_errors,
        "summary": {
            "python_file_count": len(python_files),
            "public_class_count": len(public_classes),
            "public_function_count": len(public_functions),
            "public_method_count": sum(len(item.get("methods", [])) for item in public_classes),
            "test_case_count": test_case_count,
            "implementation_python_file_count": len(implementation_python_files),
            "parse_error_count": len(parse_errors),
        },
    }


def main() -> int:
    root = Path(sys.argv[1]).resolve()
    output = Path(sys.argv[2]).resolve()
    output.write_text(json.dumps(scan(root), ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


# ---- layout / inference helpers (moved verbatim from agent2_stage3) -----------


def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    parts = set(p.parts)
    name = p.name
    return "tests" in parts or "test" in parts or name.startswith("test_") or name.endswith("_test.py") or name == "tests.py"


def test_root_for(path_str: str) -> str:
    p = PurePosixPath(path_str)
    parts = p.parts
    for idx, part in enumerate(parts):
        if part in {"tests", "test"}:
            return str(PurePosixPath(*parts[: idx + 1]))
    if p.name.startswith("test") or p.name == "tests.py":
        return str(p)
    if len(parts) > 1:
        return str(PurePosixPath(*parts[:-1]))
    return str(p)


def unique_existing(paths: list[str], root: Path) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in paths:
        rel = str(item).strip().lstrip("/")
        if not rel or rel in seen:
            continue
        if (root / rel).exists():
            seen.add(rel)
            out.append(rel)
    return out


def infer_package_files(root: Path, env_spec: dict[str, Any]) -> list[str]:
    candidates = [str(item) for item in env_spec.get("package_files", []) if str(item).strip()]
    candidates.extend(
        [
            "pyproject.toml",
            "setup.py",
            "setup.cfg",
            "tox.ini",
            "pytest.ini",
            "requirements.txt",
            "requirements-dev.txt",
        ]
    )
    return unique_existing(candidates, root)


def infer_test_files(root: Path, env_spec: dict[str, Any], stage2_payload: dict[str, Any]) -> list[str]:
    candidates = [str(item) for item in env_spec.get("test_files", []) if str(item).strip()]
    candidates.extend([path for path in stage2_payload.get("python_files", []) if is_test_path(str(path))])
    if not candidates:
        for path in root.rglob("*.py"):
            rel = path.relative_to(root).as_posix()
            if is_test_path(rel):
                candidates.append(rel)
    return unique_existing(candidates, root)


def infer_fixture_files(root: Path, env_spec: dict[str, Any]) -> list[str]:
    return unique_existing([str(item) for item in env_spec.get("fixture_files", []) if str(item).strip()], root)


# ---- test-output parsing (canonical orchestrator-side twin of TEST_SH) --------


def parse_test_output(text: str) -> TestReport:
    """Parse a pytest-style log into a TestReport.

    Mirrors the summary counting the in-container ``TEST_SH`` does (``N passed``,
    ``N failed``, ``N error(s)``, ``collected N items``). Exposed here so triage /
    future non-container callers parse results the same way the verifier does,
    instead of re-inventing the regex a fifth time.
    """
    import re

    passed = failed = errors = 0
    collected: int | None = None
    for line in text.splitlines():
        collect_match = re.search(r"collected\s+(\d+)\s+items?", line)
        if collect_match:
            collected = int(collect_match.group(1))
        for count, kind in re.findall(r"(\d+)\s+(passed|failed|error|errors)", line):
            value = int(count)
            if kind == "passed":
                passed += value
            elif kind == "failed":
                failed += value
            else:
                errors += value
    return TestReport(passed=passed, failed=failed, errors=errors, collected=collected)


class PythonAdapter:
    """LanguageAdapter for Python + pytest/unittest repositories."""

    language = "python"

    def scanner_code(self) -> str:
        return SCANNER_CODE

    def scanner_image(self) -> str:
        return config.DEFAULT_SCANNER_IMAGE

    def is_test_path(self, path: str) -> bool:
        return is_test_path(path)

    def test_root_for(self, path: str) -> str:
        return test_root_for(path)

    def infer_package_files(self, root: Path, env_spec: dict[str, Any]) -> list[str]:
        return infer_package_files(root, env_spec)

    def infer_test_files(self, root: Path, env_spec: dict[str, Any], stage2_payload: dict[str, Any]) -> list[str]:
        return infer_test_files(root, env_spec, stage2_payload)

    def infer_fixture_files(self, root: Path, env_spec: dict[str, Any]) -> list[str]:
        return infer_fixture_files(root, env_spec)

    def parse_test_output(self, text: str) -> TestReport:
        return parse_test_output(text)

    def default_base_image(self) -> str:
        return config.DEFAULT_SCANNER_IMAGE

    def dataset_tags(self, project_name: str) -> list[str]:
        return ["code-generation", "0-to-1", "teamfactory", self.language, project_name]


# A module-level assertion that PythonAdapter actually satisfies the Protocol.
_: LanguageAdapter = PythonAdapter()
