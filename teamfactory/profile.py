"""ProfileStage: the deterministic "画像" node, and the entry when enabled.

It runs before agent1 so an unsuitable repo is rejected *before* 30+ minutes of
env-solving, not after. It ships the stdlib-only ``profile_probe`` to the docker
host, shallow-clones the repo there, runs the probe, and records the profile. The
conditional graph then routes on ``suitability`` (see ``graph.build_graph``):
``unsuitable`` -> dropped here, ``good``/``hard`` -> agent1.

Design choice -- **fail open**: a probe or clone hiccup must not lose a repo, so
on any error we record a fallback ``good`` profile and let agent1 try. The profile
only sets the default path; being wrong costs at most one extra agent attempt,
while dropping on a transient git error would silently shrink the corpus.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from teamfactory import profile_probe
from teamfactory.adapters import supported_languages
from teamfactory.artifacts import ItemRef, append_jsonl, item_dir, now_ts, write_stage
from teamfactory.graph import StageResult
from teamfactory.remote import q, run_remote, scp_from_remote
from teamfactory.repo_source import is_local_source, local_path_from_source

PROFILE_STAGE_SCHEMA = "teamfactory.profile_stage.v1"


def is_unsuitable(profile: dict) -> bool:
    """Conditional-edge predicate: this repo should be rejected at the profile gate."""
    return str(profile.get("suitability") or "").lower() == "unsuitable"


def _fallback_profile(reason: str) -> dict[str, Any]:
    """A neutral profile used when probing fails, so the item proceeds (fail-open)."""
    return {
        "schema_version": profile_probe.PROFILE_SCHEMA,
        "language": "python",
        "ecosystem": "unknown",
        "test_framework": "unknown",
        "has_tests": True,
        "runtime_needs": {"tty": False, "gpu": False, "network": False, "external_services": [], "system_packages": []},
        "size": {"files": 0, "loc": 0, "test_cases_est": 0},
        "suitability": "good",
        "suitability_reason": reason,
    }


class ProfileStage:
    name = "profile"

    def run(self, args: Any, ref: ItemRef) -> StageResult:
        remote_task_dir = f"{str(args.remote_work_root).rstrip('/')}/{ref.task_id}"
        try:
            profile = self.profile_remote(args, ref, remote_task_dir)
            status = f"profile_{profile.get('suitability', 'unknown')}"
            row = {
                "schema_version": PROFILE_STAGE_SCHEMA,
                "status": status,
                "remote_task_dir": remote_task_dir,
                "profile": profile,
            }
            write_stage(
                args, ref, self.name, row,
                event_row={
                    "status": status,
                    "suitability": profile.get("suitability"),
                    "language": profile.get("language"),
                    "runtime_needs": profile.get("runtime_needs"),
                },
            )
            if is_unsuitable(profile):
                # Route-off happens in the graph; also stream it so the rejection and
                # its reason are auditable next to the successes.
                append_jsonl(
                    args.output,
                    {
                        "task_id": ref.task_id,
                        "url": ref.url,
                        "status": "profile_unsuitable",
                        "suitability_reason": profile.get("suitability_reason"),
                        "timestamp": now_ts(),
                    },
                )
            # SUCCESS regardless of suitability: profiling itself succeeded. Whether
            # the item advances or is dropped is the conditional graph's decision.
            return StageResult.success()
        except Exception as exc:
            reason = f"profile probe failed, fail-open to normal path: {exc!r}"
            write_stage(
                args, ref, self.name,
                {"schema_version": PROFILE_STAGE_SCHEMA, "status": "profile_error", "error": repr(exc),
                 "remote_task_dir": remote_task_dir, "profile": _fallback_profile(reason)},
            )
            append_jsonl(
                args.error_output,
                {"task_id": ref.task_id, "url": ref.url, "stage": self.name, "attempt": ref.attempt,
                 "error": repr(exc), "timestamp": now_ts()},
            )
            return StageResult.success()

    def profile_remote(self, args: Any, ref: ItemRef, remote_task_dir: str) -> dict[str, Any]:
        """Shallow-clone + probe on the docker host; return the profile dict.

        The probe is our own ``profile_probe`` module source, shipped and run with a
        bare ``python3`` (stdlib-only) -- the same shipping trick the AST scanner
        uses, so there is one source of truth for the logic and it is unit-tested
        locally.
        """
        probe_src = Path(profile_probe.__file__).read_text(encoding="utf-8")
        remote_probe = f"{remote_task_dir}/profile_probe.py"
        remote_clone = f"{remote_task_dir}/profile_src"
        remote_out = f"{remote_task_dir}/profile.json"
        supported = ",".join(supported_languages())

        if is_local_source(ref.url):
            src_path = local_path_from_source(ref.url)
            clone_cmd = f"rm -rf {q(remote_clone)}; cp -a {q(src_path)} {q(remote_clone)}"
        else:
            clone_cmd = f"rm -rf {q(remote_clone)}; git clone --depth 1 --quiet {q(ref.url)} {q(remote_clone)}"

        script = f"""
set -euo pipefail
mkdir -p {q(remote_task_dir)}
cat > {q(remote_probe)} <<'PYPROBE'
{probe_src}
PYPROBE
{clone_cmd}
python3 {q(remote_probe)} {q(remote_clone)} {q(remote_out)} {q(supported)}
test -s {q(remote_out)}
"""
        result = run_remote(args, script, timeout=int(getattr(args, "profile_timeout", 600)))
        if result.returncode != 0:
            raise RuntimeError(f"profile probe remote failed: {result.stdout[-4000:]}")
        local_out = item_dir(args, ref.task_id) / "profile.json"
        scp = scp_from_remote(args, remote_out, local_out)
        if scp.returncode != 0:
            raise RuntimeError(f"copy profile output failed: {scp.stdout[-4000:]}")
        return json.loads(local_out.read_text(encoding="utf-8"))
