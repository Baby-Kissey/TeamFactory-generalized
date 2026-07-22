from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from teamfactory.artifacts import ItemRef
from teamfactory.repo_source import local_path_from_source

# The offline path is a deterministic test double for the two model stages. It
# lets the whole single-machine pipeline run end-to-end with no model endpoint
# and no network: Agent1 copies a local repo and infers a plausible env, Agent2
# renders a spec-compliant start.md from the Stage2 AST payload. Everything else
# in the pipeline (the real Docker AST scan, materialization, image build/save)
# runs unchanged.

PACKAGE_FILE_CANDIDATES = [
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "tox.ini",
    "pytest.ini",
    "requirements.txt",
    "requirements-dev.txt",
]


def _is_test_rel(rel: str) -> bool:
    parts = rel.replace("\\", "/").split("/")
    name = parts[-1]
    return (
        "tests" in parts
        or "test" in parts
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name == "tests.py"
        or name == "conftest.py"
    )


def offline_agent1_row(args: Any, ref: ItemRef, remote_task_dir: str) -> dict[str, Any]:
    """Copy a local repo into the task workspace and synthesize an Agent1 row.

    Requires the local executor (single-machine): ``remote_task_dir`` is a real
    local path.
    """
    src = Path(local_path_from_source(ref.url)).expanduser()
    if not src.is_dir():
        raise RuntimeError(f"offline agent1 requires a local repo directory, got: {src}")
    task_dir = Path(remote_task_dir)
    repo_dir = task_dir / "repo"
    task_dir.mkdir(parents=True, exist_ok=True)
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    shutil.copytree(
        src,
        repo_dir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", ".pytest_cache"),
    )

    test_files: list[str] = []
    package_files: list[str] = []
    py_total = 0
    for path in sorted(repo_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_dir).as_posix()
        if rel.endswith(".py"):
            py_total += 1
        if _is_test_rel(rel):
            if rel.endswith(".py"):
                test_files.append(rel)
    for candidate in PACKAGE_FILE_CANDIDATES:
        if (repo_dir / candidate).is_file():
            package_files.append(candidate)

    base_image = str(getattr(args, "offline_base_image", "debian:slim") or "debian:slim")
    env_spec = {
        "base_image": base_image,
        "python_version": "3.11",
        "install_commands": ["python -m pip install -e ."] if package_files else [],
        "test_commands": ["python -m pytest -q"],
        "package_files": package_files,
        "test_files": test_files,
        "fixture_files": [],
        "env_notes": ["offline stub: env inferred deterministically, oracle not executed"],
    }
    return {
        "schema_version": "teamfactory.agent1.v1",
        "status": "agent1_passed",
        "env_spec": env_spec,
        "oracle_report": {
            "ok": True,
            "returncode": 0,
            "passed": 0,
            "failed": 0,
            "errors": 0,
            "collected": len(test_files),
            "stdout_tail": "offline stub: oracle not executed",
        },
        "docker": {
            "image": base_image,
            "container": f"offline-{ref.task_id}",
            "dockerfile_path": "generated/Dockerfile",
            "used_existing_dockerfile": False,
        },
        "commands": {
            "clone": f"cp -a {src} {repo_dir}",
            "docker_build": "(offline stub)",
            "oracle_run": "(offline stub)",
            "cleanup": "",
        },
        "notes": f"offline stub for {ref.url}; {py_total} python files copied",
    }


def _render_tree(impl_py_files: list[str]) -> str:
    shown = impl_py_files[:14]
    lines = ["workspace/"]
    for index, rel in enumerate(shown):
        connector = "└──" if index == len(shown) - 1 else "├──"
        lines.append(f"{connector} {rel}")
    return "\n".join(lines)


def render_offline_start_md(project_name: str, payload: dict[str, Any]) -> str:
    artifact = payload if "implementation_python_files" in payload else payload.get("artifact", payload)
    impl_files = [str(p) for p in artifact.get("implementation_python_files", []) if str(p).endswith(".py")]
    if len(impl_files) < 5:
        impl_files = [str(p) for p in artifact.get("python_files", []) if str(p).endswith(".py") and not _is_test_rel(str(p))]
    functions = artifact.get("public_functions", []) or []
    classes = artifact.get("public_classes", []) or []

    if functions:
        fn = functions[0]
        fn_name = str(fn.get("name") or "run")
        fn_sig = str(fn.get("signature") or f"def {fn_name}(...):")
        fn_doc = str(fn.get("docstring") or "").strip().splitlines()[0:1]
        fn_doc_line = fn_doc[0] if fn_doc else f"Public entry point {fn_name}."
    elif classes:
        cls = classes[0]
        fn_name = str(cls.get("name") or "Client")
        fn_sig = f"class {fn_name}: ..."
        fn_doc_line = str(cls.get("docstring") or f"Public class {fn_name}.").strip().splitlines()[0] if (cls.get("docstring")) else f"Public class {fn_name}."
    else:
        fn_name = "run"
        fn_sig = "def run(value: str) -> str:"
        fn_doc_line = "Public entry point."

    tree = _render_tree(impl_files)
    return f"""## {project_name} Project Introduction and Goals

{project_name} is a Python library reconstructed from its public behavior
contract. The goal is to rebuild the entire project from an empty workspace so
that its public API behaves as documented and its own test suite passes.

## Natural Language Instructions (Prompt)

1. Implement every module shown in the project directory structure below.
2. Expose the public API described in the API Usage Guide with matching
   signatures and behavior.
3. Do not fetch anything from the network; all dependencies are pre-installed.
4. Ensure the project is importable and runnable directly from /workspace.

## Environment Configuration

All implementation paths must be relative to /workspace. Never create, write, or use /testbed.

### Python Version

Python 3.11.

### Core Dependency Library Versions

Standard library only unless the project files declare otherwise.

## {project_name} Project Architecture

### Project Directory Structure

```text
{tree}
```

## API Usage Guide

### Core API

#### 1. Module Import

```python
import {project_name.replace('-', '_')}
```

Imports the package and exposes its public entry points.

#### 2. {fn_name} - primary public entry point

**Function**: {fn_doc_line}

**Function Signature**:

```python
{fn_sig}
    '''{fn_doc_line}'''
```

**Parameter Description**: Parameters follow the signature above.

**Returns**: The documented result of {fn_name} as described by the behavior contract.

**Input and Output Example**:

```python
result = {fn_name}(...)  # returns the documented value
```

## Usage Example

```python
import {project_name.replace('-', '_')}
# call the public API described above and observe its documented behavior
```

## Detailed Function Implementation Nodes

### Node 1: Core public behavior

**Function Description**: Implement the primary public behavior of {project_name}
so the public API produces the documented results for valid input.

**Handling Strategy**: Follow the signatures in the Core API section; validate
inputs and raise the project's documented exceptions on invalid input.

**Input and Output Examples**:

```python
# normal case
result = {fn_name}(...)   # -> documented value

# error case
# invalid input raises the project's documented exception type
```
"""


def write_offline_start_md(args: Any, ref: ItemRef, remote_task_dir: str, stage2: dict[str, Any]) -> dict[str, Any]:
    project_name = ref.task_id.split("__", 1)[0].replace("local-", "").replace("github-", "") or "project"
    payload = stage2.get("artifact") or {}
    text = render_offline_start_md(project_name, payload)
    stage3_dir = Path(remote_task_dir) / "stage3"
    stage3_dir.mkdir(parents=True, exist_ok=True)
    (stage3_dir / "start.md").write_text(text, encoding="utf-8")
    return {
        "status": "stage3_passed",
        "project_name": project_name,
        "start_md_path": "stage3/start.md",
        "core_api_count": 2,
        "node_count": 1,
        "notes": "offline stub: start.md rendered deterministically from Stage2 AST payload",
    }
