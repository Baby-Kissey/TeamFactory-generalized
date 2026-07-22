from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from teamfactory.executors import Executor, build_executor, q

__all__ = ["prepare_sshpass", "run_remote", "scp_from_remote", "scp_to_remote", "q", "get_executor"]


def prepare_sshpass(pass_file: str) -> None:
    """Load a password into SSHPASS if one is configured. No-op for the local
    executor and for key-based SSH.
    """
    if os.environ.get("SSHPASS"):
        return
    if not pass_file:
        return
    path = Path(pass_file)
    if path.exists():
        os.environ["SSHPASS"] = path.read_text(encoding="utf-8").strip()


def get_executor(args: Any) -> Executor:
    """Return (and cache on args) the executor backend selected by --executor."""
    cached = getattr(args, "_executor", None)
    if cached is not None:
        return cached
    executor = build_executor(args)
    try:
        args._executor = executor
    except Exception:
        pass
    return executor


def run_remote(
    args: Any,
    script: str,
    *,
    timeout: int | None = None,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return get_executor(args).run(
        script,
        timeout=timeout if timeout is not None else int(args.item_timeout),
        stdin=stdin,
    )


def scp_from_remote(args: Any, remote: str, local: str | Path) -> subprocess.CompletedProcess[str]:
    return get_executor(args).fetch(remote, local, timeout=int(args.item_timeout))


def scp_to_remote(args: Any, local: str | Path, remote: str) -> subprocess.CompletedProcess[str]:
    return get_executor(args).push(local, remote, timeout=int(args.item_timeout))
