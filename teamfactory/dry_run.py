"""dry_run: prove a materialized instance can verify *itself* before it ships.

This is the gate NLFactory2 calls ``AgentDryRun`` and the design doc calls the
"最致命缺口": every stage3 output writes a Harbor instance and a docker image, but
nothing ever checks that dropping the oracle answer into the workspace actually
scores ``reward >= 1.0``. A ``test.sh`` that miscounts, a ``reference/`` missing a
fixture, an image missing a dependency, or an oracle copy that dropped a file all
sail silently into the dataset today.

The check is exactly what a grader does: put the oracle answer in ``/workspace``
(``solve.sh``), run ``test.sh``, read the reward. Because the docker host is a
separate machine from where the instance files live (the ``ssh`` executor), we tar
``solution/`` + ``tests/``, push them to the docker host, ``docker load`` the
instance's saved image there, and run ``solve.sh && test.sh`` with the same mounts
the real verifier uses. With the ``local`` executor this all happens on one box.

Two entry points share one core:

* ``DryRunStage`` -- a graph node, wired after ``agent2_stage3`` only when
  ``--enable-dry-run`` is set, so full pipeline runs are unchanged by default.
* ``main`` -- a standalone CLI that validates instances already sitting in
  ``dataset_root`` (the acceptance test: run it over the existing 4 instances).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from teamfactory import config
from teamfactory.artifacts import ItemRef, append_jsonl, item_dir, now_ts, read_stage, write_stage
from teamfactory.graph import StageResult
from teamfactory.remote import prepare_sshpass, q, run_remote, scp_to_remote

DRY_RUN_SCHEMA = "teamfactory.dry_run.v1"


def expected_image_name(task_id: str) -> str:
    """The image tag the materializer built for this instance.

    Kept in sync with ``agent2_stage3.materialize_instance`` (imported, not
    re-derived, so the two cannot drift). Used only as a fallback when parsing
    ``docker load`` output fails.
    """
    from teamfactory.stages.agent2_stage3.stage import safe_name

    return safe_name(f"teamfactory-instance-{task_id}")


def resolve_image_archive(args: Any, task_id: str, instance_dir: Path) -> str:
    """Where the instance's saved image tar lives on the docker host.

    ``task.toml`` records the authoritative absolute path (``docker_image_archive``);
    fall back to reconstructing ``<remote_image_root>/<task_id>.tar`` the way the
    materializer named it.
    """
    task_toml = instance_dir / "task.toml"
    if task_toml.exists():
        match = re.search(r'^\s*docker_image_archive\s*=\s*"([^"]+)"', task_toml.read_text(encoding="utf-8"), re.M)
        if match and match.group(1).strip():
            return match.group(1).strip()
    root = str(getattr(args, "remote_image_root", "") or "").rstrip("/")
    if not root:
        raise ValueError(f"{task_id}: task.toml has no docker_image_archive and --remote-image-root is unset")
    return f"{root}/{task_id}.tar"


def dry_run_instance(
    args: Any,
    task_id: str,
    instance_dir: str | Path,
    image_archive: str,
    *,
    timeout: int,
) -> dict[str, Any]:
    """Run ``solve.sh && test.sh`` for one materialized instance; return the report.

    The returned dict always has ``reward`` and ``returncode``; the caller decides
    pass/fail on ``reward >= 1.0``.
    """
    instance_dir = Path(instance_dir)
    solution = instance_dir / "solution"
    tests = instance_dir / "tests"
    if not solution.is_dir() or not tests.is_dir():
        raise FileNotFoundError(f"{task_id}: missing solution/ or tests/ under {instance_dir}")

    # Only the two directories the container mounts are shipped.
    local_tar = item_dir(args, task_id) / "dryrun_instance.tar.gz"
    with tarfile.open(local_tar, "w:gz") as tf:
        tf.add(solution, arcname=f"{task_id}/solution")
        tf.add(tests, arcname=f"{task_id}/tests")
    remote_tar = f"/tmp/{task_id}-dryrun-instance.tar.gz"
    scp = scp_to_remote(args, local_tar, remote_tar)
    if scp.returncode != 0:
        raise RuntimeError(f"{task_id}: push dry-run instance failed: {scp.stdout[-4000:]}")

    fallback_image = f"{expected_image_name(task_id)}:latest"
    script = f"""
set -euo pipefail
archive={q(image_archive)}
test -s "$archive"
# `docker load` prints e.g. "Loaded image: teamfactory-instance-foo:latest".
load_out=$(docker load -i "$archive")
image=$(printf '%s\\n' "$load_out" | sed -n 's/^Loaded image: //p' | head -n1)
if [ -z "$image" ]; then image={q(fallback_image)}; fi
work=$(mktemp -d /tmp/{task_id}-dryrun-XXXXXX)
logs=$(mktemp -d /tmp/{task_id}-dryrun-logs-XXXXXX)
tar -xzf {q(remote_tar)} -C "$work"
inst="$work/{task_id}"
set +e
docker run --rm \\
  -v "$inst/solution:/solution" \\
  -v "$inst/tests:/tests" \\
  -v "$logs:/logs" \\
  "$image" \\
  bash -lc "/solution/solve.sh && /tests/test.sh"
rc=$?
set -e
python3 - "$logs/verifier/report.json" "$logs/verifier/test-stdout.txt" "$rc" "$image" <<'PY'
import json, pathlib, sys
report_path, stdout_path, rc, image = sys.argv[1:5]
report = {{"reward": 0.0, "returncode": int(rc), "image": image}}
p = pathlib.Path(report_path)
if p.exists():
    report.update(json.load(open(report_path, encoding="utf-8")))
s = pathlib.Path(stdout_path)
if s.exists():
    report["stdout_tail"] = s.read_text(encoding="utf-8", errors="replace")[-6000:]
print(json.dumps(report, ensure_ascii=False))
PY
# Cleanup must never fail the verifier: the container writes /logs as root, so
# an unprivileged rm of those files returns non-zero under `set -e` and would
# otherwise mask the real reward (making a plain test failure look like an error).
rm -rf "$work" "$logs" {q(remote_tar)} 2>/dev/null || true
"""
    result = run_remote(args, script, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"{task_id}: dry-run verifier failed (rc={result.returncode}): {result.stdout[-6000:]}")
    for line in reversed(result.stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{"):
            return json.loads(stripped)
    raise ValueError(f"{task_id}: dry-run output missing report: {result.stdout[-1000:]}")


class DryRunStage:
    """Graph node: dry-run the instance ``agent2_stage3`` just materialized.

    A passing dry-run advances; a failing one is a real ``FAILED`` -- the instance
    does not self-verify and should not be trusted. Wired only when
    ``--enable-dry-run`` is set (see ``graph.build_graph``).
    """

    name = "dry_run"

    def run(self, args: Any, ref: ItemRef) -> StageResult:
        try:
            stage3 = read_stage(args, ref.task_id, "agent2_stage3", {})
            if stage3.get("status") != "stage3_passed":
                return StageResult.filtered(f"no materialized instance ({stage3.get('status')!r})")
            outputs = stage3.get("outputs") or {}
            instance_dir = outputs.get("dataset_instance_dir")
            image_archive = outputs.get("docker_image_archive")
            if not instance_dir or not image_archive:
                raise ValueError("agent2_stage3 outputs missing dataset_instance_dir/docker_image_archive")
            report = dry_run_instance(
                args, ref.task_id, instance_dir, image_archive,
                timeout=int(getattr(args, "dry_run_timeout", 1200)),
            )
            reward = float(report.get("reward") or 0.0)
            passed = reward >= 1.0
            status = "dry_run_passed" if passed else "dry_run_failed"
            write_stage(
                args, ref, self.name,
                {"schema_version": DRY_RUN_SCHEMA, "status": status, "reward": reward, "report": report},
                event_row={"status": status, "reward": reward},
            )
            if passed:
                return StageResult.success()
            return StageResult.failed(
                f"dry_run reward {reward:.4g} < 1.0: oracle answer does not pass test.sh "
                f"(returncode={report.get('returncode')}); instance is not self-verifying"
            )
        except Exception as exc:
            write_stage(args, ref, self.name, {"schema_version": DRY_RUN_SCHEMA, "status": "dry_run_error", "error": repr(exc)})
            return StageResult.failed(repr(exc))


# --------------------------------------------------------------------------- CLI


def discover_instances(dataset_root: Path, task_ids: list[str]) -> list[tuple[str, Path]]:
    """Instances to validate: the requested ids, or every dir with a task.toml."""
    if task_ids:
        return [(tid, dataset_root / tid) for tid in task_ids]
    found = []
    for child in sorted(dataset_root.iterdir()):
        if child.is_dir() and (child / "task.toml").exists():
            found.append((child.name, child))
    return found


def build_cli_args(parsed: argparse.Namespace) -> SimpleNamespace:
    """A minimal args object carrying just what the executor + helpers read."""
    return SimpleNamespace(
        executor=parsed.executor,
        remote_host=parsed.remote_host,
        remote_user=parsed.remote_user,
        ssh_port=parsed.ssh_port,
        ssh_connect_timeout=parsed.ssh_connect_timeout,
        ssh_pass_file=parsed.ssh_pass_file,
        remote_image_root=parsed.remote_image_root,
        work_dir=parsed.work_dir,
        item_timeout=parsed.dry_run_timeout,
        dry_run_timeout=parsed.dry_run_timeout,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m teamfactory.dry_run",
        description="Dry-run existing Harbor instances: oracle answer must score reward>=1.0.",
    )
    parser.add_argument("--dataset-root", default=config.DEFAULT_DATASET_ROOT)
    parser.add_argument("--task-id", action="append", default=[], help="validate only these ids (repeatable); default: all")
    parser.add_argument("--report", default="", help="write a JSONL summary here (default: <work-dir>/dry_run_report.jsonl)")
    parser.add_argument("--work-dir", default=config.DEFAULT_WORK_DIR)
    parser.add_argument("--executor", default=config.DEFAULT_EXECUTOR)
    parser.add_argument("--remote-host", default=config.DEFAULT_REMOTE_HOST)
    parser.add_argument("--remote-user", default=config.DEFAULT_REMOTE_USER)
    parser.add_argument("--ssh-port", type=int, default=config.DEFAULT_SSH_PORT)
    parser.add_argument("--ssh-connect-timeout", type=int, default=15)
    parser.add_argument("--ssh-pass-file", default=config.DEFAULT_SSH_PASS_FILE)
    parser.add_argument("--remote-image-root", default=config.DEFAULT_REMOTE_IMAGE_ROOT)
    parser.add_argument("--dry-run-timeout", type=int, default=1200)
    parsed = parser.parse_args(argv)

    dataset_root = Path(parsed.dataset_root)
    if not dataset_root.is_dir():
        print(f"dataset-root not found: {dataset_root}", file=sys.stderr)
        return 2
    instances = discover_instances(dataset_root, parsed.task_id)
    if not instances:
        print(f"no instances with task.toml under {dataset_root}", file=sys.stderr)
        return 2

    args = build_cli_args(parsed)
    prepare_sshpass(args.ssh_pass_file)
    report_path = Path(parsed.report) if parsed.report else Path(parsed.work_dir) / "dry_run_report.jsonl"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("", encoding="utf-8")  # fresh run

    passed = failed = errored = 0
    print(f"dry-run {len(instances)} instance(s) from {dataset_root} (executor={args.executor})", flush=True)
    for task_id, instance_dir in instances:
        try:
            image_archive = resolve_image_archive(args, task_id, instance_dir)
            report = dry_run_instance(args, task_id, instance_dir, image_archive, timeout=parsed.dry_run_timeout)
            reward = float(report.get("reward") or 0.0)
            ok = reward >= 1.0
            passed += ok
            failed += (not ok)
            verdict = "PASS" if ok else "FAIL"
            detail = f"reward={reward:.4g} passed={report.get('passed')} total={report.get('total')} rc={report.get('returncode')}"
            row = {"task_id": task_id, "verdict": verdict, "reward": reward, "report": report, "timestamp": now_ts()}
        except Exception as exc:  # noqa: BLE001 -- one bad instance must not stop the sweep
            errored += 1
            verdict = "ERROR"
            detail = repr(exc)
            row = {"task_id": task_id, "verdict": verdict, "error": repr(exc), "timestamp": now_ts()}
        append_jsonl(report_path, row)
        print(f"  [{verdict}] {task_id}  {detail}", flush=True)

    total = len(instances)
    print(f"\nsummary: {passed}/{total} PASS, {failed} FAIL, {errored} ERROR  -> {report_path}", flush=True)
    # Nonzero exit if anything did not self-verify: this is a gate, not a report.
    return 0 if (failed == 0 and errored == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
