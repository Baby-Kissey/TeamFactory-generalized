"""CapabilityProbe: look at what the target host can actually do, before relying on it.

The §05 pain (docker that cannot pull images, containers that cannot reach the host
proxy) all came from the pipeline *assuming* the target's capabilities. This probes
them once so the pipeline can see the environment before it commits to a plan:
is there a docker daemon, a GPU, outbound network, can it pull images, how many
cores. The gather step is a thin shell script; the interpretation
(``parse_capabilities``) is pure and unit-tested.

Not auto-wired into the scheduler (that would change default behavior). Use it as
a standalone check (``python -m teamfactory.capabilities``) or call
``probe_capabilities(args)`` from an integration that wants to clamp tp/pp to
``max_parallel`` or route GPU repos to a GPU host.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from teamfactory import config
from teamfactory.remote import prepare_sshpass, run_remote

# Emitted on the target host; stdlib-free (pure shell + one python3 json.dumps).
GATHER_SCRIPT = r"""
set -uo pipefail
has_docker=false; docker_info_ok=false; pull_ok=null
if command -v docker >/dev/null 2>&1; then
  has_docker=true
  if docker info >/dev/null 2>&1; then docker_info_ok=true; fi
fi
nvidia_smi_ok=false; nvidia_dev=false
if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then nvidia_smi_ok=true; fi
if ls /dev/nvidia0 >/dev/null 2>&1; then nvidia_dev=true; fi
registry_reachable=false
if command -v getent >/dev/null 2>&1 && getent hosts registry-1.docker.io >/dev/null 2>&1; then registry_reachable=true; fi
if [ "${PROBE_PULL:-0}" = "1" ] && [ "$docker_info_ok" = "true" ]; then
  if timeout 40 docker pull busybox:latest >/dev/null 2>&1; then pull_ok=true; else pull_ok=false; fi
fi
nproc_val=$(nproc 2>/dev/null || echo 1)
python3 - "$has_docker" "$docker_info_ok" "$nvidia_smi_ok" "$nvidia_dev" "$registry_reachable" "$pull_ok" "$nproc_val" <<'PY'
import json, sys
b = lambda s: s == "true"
has_docker, docker_info_ok, nvidia_smi_ok, nvidia_dev, registry_reachable, pull_ok, nproc = sys.argv[1:8]
print(json.dumps({
    "has_docker": b(has_docker),
    "docker_info_ok": b(docker_info_ok),
    "nvidia_smi_ok": b(nvidia_smi_ok),
    "nvidia_dev": b(nvidia_dev),
    "registry_reachable": b(registry_reachable),
    "pull_ok": None if pull_ok == "null" else b(pull_ok),
    "nproc": int(nproc) if nproc.isdigit() else 1,
}))
PY
"""


@dataclass(frozen=True)
class Capabilities:
    has_docker: bool = False
    has_gpu: bool = False
    has_network: bool = False
    can_pull_images: bool = False
    cpu_count: int = 1
    max_parallel: int = 1
    raw: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "has_docker": self.has_docker,
            "has_gpu": self.has_gpu,
            "has_network": self.has_network,
            "can_pull_images": self.can_pull_images,
            "cpu_count": self.cpu_count,
            "max_parallel": self.max_parallel,
            "raw": self.raw,
        }


def parse_capabilities(evidence: dict[str, Any]) -> Capabilities:
    """Interpret the raw host signals into decisions the pipeline can act on."""
    has_docker = bool(evidence.get("has_docker")) and bool(evidence.get("docker_info_ok"))
    has_gpu = bool(evidence.get("nvidia_smi_ok")) or bool(evidence.get("nvidia_dev"))
    has_network = bool(evidence.get("registry_reachable"))
    pull_ok = evidence.get("pull_ok")
    # If the pull was not tested, fall back to registry reachability as a proxy;
    # §05 showed reachability != pullable, so an explicit pull test is preferred.
    can_pull_images = bool(pull_ok) if pull_ok is not None else has_network
    cpu_count = max(1, int(evidence.get("nproc") or 1))
    max_parallel = max(1, cpu_count - 2)
    return Capabilities(
        has_docker=has_docker,
        has_gpu=has_gpu,
        has_network=has_network,
        can_pull_images=can_pull_images,
        cpu_count=cpu_count,
        max_parallel=max_parallel,
        raw=dict(evidence),
    )


def probe_capabilities(args: Any, *, test_pull: bool = False) -> Capabilities:
    """Gather capabilities from the executor target and interpret them."""
    # run_remote does not forward env vars over SSH, so set the flag inline.
    prelude = f"PROBE_PULL={'1' if test_pull else '0'}\n"
    result = run_remote(args, prelude + GATHER_SCRIPT, timeout=int(getattr(args, "item_timeout", 120)))
    for line in reversed((result.stdout or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith("{"):
            return parse_capabilities(json.loads(stripped))
    raise RuntimeError(f"capability probe returned no JSON (rc={result.returncode}): {(result.stdout or '')[-2000:]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m teamfactory.capabilities",
        description="Probe what the executor target host can do (docker/gpu/network/cores).",
    )
    parser.add_argument("--executor", default=config.DEFAULT_EXECUTOR)
    parser.add_argument("--remote-host", default=config.DEFAULT_REMOTE_HOST)
    parser.add_argument("--remote-user", default=config.DEFAULT_REMOTE_USER)
    parser.add_argument("--ssh-port", type=int, default=config.DEFAULT_SSH_PORT)
    parser.add_argument("--ssh-connect-timeout", type=int, default=15)
    parser.add_argument("--ssh-pass-file", default=config.DEFAULT_SSH_PASS_FILE)
    parser.add_argument("--item-timeout", type=int, default=120)
    parser.add_argument("--test-pull", action="store_true", help="actually try `docker pull busybox` (slower, definitive)")
    parsed = parser.parse_args(argv)

    args = SimpleNamespace(
        executor=parsed.executor, remote_host=parsed.remote_host, remote_user=parsed.remote_user,
        ssh_port=parsed.ssh_port, ssh_connect_timeout=parsed.ssh_connect_timeout,
        ssh_pass_file=parsed.ssh_pass_file, item_timeout=parsed.item_timeout,
    )
    prepare_sshpass(args.ssh_pass_file)
    caps = probe_capabilities(args, test_pull=parsed.test_pull)
    print(json.dumps(caps.as_dict(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
