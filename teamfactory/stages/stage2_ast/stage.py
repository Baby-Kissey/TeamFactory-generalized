from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from teamfactory.adapters import get_adapter
from teamfactory.artifacts import ItemRef, append_jsonl, item_dir, now_ts, read_stage, write_json, write_stage
from teamfactory.graph import StageResult
from teamfactory.remote import q, run_remote, scp_from_remote


STAGE2_SCHEMA = "teamfactory.stage2_ast.v1"
MIN_IMPLEMENTATION_PY_FILES = 5


class Stage2AstStage:
    name = "stage2_ast"

    def run(self, args: Any, ref: ItemRef) -> StageResult:
        try:
            agent1 = read_stage(args, ref.task_id, "agent1", {})
            if agent1.get("status") != "agent1_passed":
                raise ValueError(f"Agent1 is not passed: {agent1.get('status')!r}")
            remote_task_dir = str(agent1.get("remote_task_dir") or "").rstrip("/")
            if not remote_task_dir:
                raise ValueError("Agent1 output missing remote_task_dir")
            remote_repo = f"{remote_task_dir}/repo"
            scanner_path = f"{remote_task_dir}/stage2_ast_scan.py"
            remote_output = f"{remote_task_dir}/stage2_ast.json"
            local_payload = item_dir(args, ref.task_id) / "stage2_ast_payload.json"
            # The language-specific scanner and its runtime image now come from the
            # LanguageAdapter, chosen by the profile stage when it ran (default
            # Python). An explicit --scanner-image still wins.
            profile = read_stage(args, ref.task_id, "profile", {}) or {}
            language = str((profile.get("profile") or {}).get("language") or "python")
            adapter = get_adapter(language)
            scanner_code = adapter.scanner_code()
            scanner_image = str(getattr(args, "scanner_image", "") or adapter.scanner_image())
            # --entrypoint python3 so the scan runs regardless of the base
            # image's default entrypoint (some images ship a non-shell one).
            script = f"""
set -euo pipefail
cat > {q(scanner_path)} <<'PYSCAN'
{scanner_code}
PYSCAN
docker run --rm --entrypoint python3 \
  -v {q(remote_repo)}:/repo:ro \
  -v {q(remote_task_dir)}:/out \
  {q(scanner_image)} \
  /out/stage2_ast_scan.py /repo /out/stage2_ast.json
test -s {q(remote_output)}
"""
            result = run_remote(args, script, timeout=int(args.stage2_timeout))
            if result.returncode != 0:
                raise RuntimeError(f"stage2 docker ast scan failed: {result.stdout[-4000:]}")
            scp = scp_from_remote(args, remote_output, local_payload)
            if scp.returncode != 0:
                raise RuntimeError(f"copy stage2 output failed: {scp.stdout[-4000:]}")
            payload = json.loads(local_payload.read_text(encoding="utf-8"))
            implementation_py_count = int((payload.get("summary") or {}).get("implementation_python_file_count") or 0)
            if implementation_py_count < MIN_IMPLEMENTATION_PY_FILES:
                row = {
                    "schema_version": STAGE2_SCHEMA,
                    "status": "stage2_filtered",
                    "filter_reason": "implementation_python_file_count_lt_5",
                    "implementation_python_file_count": implementation_py_count,
                    "min_implementation_python_files": MIN_IMPLEMENTATION_PY_FILES,
                    "input": {
                        "agent1_stage_path": str(item_dir(args, ref.task_id) / "agent1.json"),
                        "agent1_status": agent1.get("status"),
                        "remote_task_dir": remote_task_dir,
                        "remote_repo": remote_repo,
                        "repo_url": ref.url,
                        "docker_image": (agent1.get("docker") or {}).get("image"),
                    },
                    "summary": payload.get("summary", {}),
                    "artifact": payload,
                }
                write_stage(
                    args,
                    ref,
                    self.name,
                    row,
                    event_row={"status": row["status"], "filter_reason": row["filter_reason"], "summary": row["summary"]},
                )
                # Too small to make a task from. A deliberate drop, so retrying it
                # would only burn the same work again.
                return StageResult.filtered(row["filter_reason"])
            row = {
                "schema_version": STAGE2_SCHEMA,
                "status": "stage2_passed",
                "input": {
                    "agent1_stage_path": str(item_dir(args, ref.task_id) / "agent1.json"),
                    "agent1_status": agent1.get("status"),
                    "remote_task_dir": remote_task_dir,
                    "remote_repo": remote_repo,
                    "repo_url": ref.url,
                    "docker_image": (agent1.get("docker") or {}).get("image"),
                },
                "scanner": {
                    "docker_image": scanner_image,
                    "remote_scanner_path": scanner_path,
                    "remote_output_path": remote_output,
                    "local_payload_path": str(local_payload),
                },
                "annotations": {
                    "public_classes": "Public top-level Python classes; private names beginning with '_' are excluded.",
                    "public_functions": "Public module-level Python functions; private names beginning with '_' are excluded.",
                    "methods": "Public methods attached to each public class, with signatures and metadata.",
                    "return_hints": "Return annotation and sampled return expressions from AST.",
                    "raises": "Raised exception expressions collected from AST Raise nodes.",
                    "calls": "Unique call targets observed in the AST subtree.",
                    "project_tree": "Repository file tree excluding common generated/cache directories; retained as evidence and may include tests.",
                    "implementation_tree": "Repository file tree excluding common generated/cache directories and test files/directories. Use this tree for start.md Project Directory Structure.",
                    "implementation_python_files": "Non-test Python files in implementation_tree. Items with fewer than five are filtered before Agent2.",
                    "test_case_count": "Approximate pytest/unittest test case count from test files and test_* functions/methods.",
                },
                "summary": payload.get("summary", {}),
                "artifact": payload,
            }
            write_stage(
                args,
                ref,
                self.name,
                row,
                event_row={"status": row["status"], "summary": row["summary"]},
            )
            return StageResult.success()
        except Exception as exc:
            row = {
                "schema_version": STAGE2_SCHEMA,
                "status": "stage2_error",
                "attempt": ref.attempt,
                "error": repr(exc),
            }
            write_stage(args, ref, self.name, row)
            append_jsonl(
                args.error_output,
                {
                    "task_id": ref.task_id,
                    "url": ref.url,
                    "stage": self.name,
                    "attempt": ref.attempt,
                    "error": repr(exc),
                    "timestamp": now_ts(),
                },
            )
            return StageResult.failed(repr(exc))
