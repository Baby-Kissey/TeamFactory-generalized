from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Any


def q(value: str | Path) -> str:
    return shlex.quote(str(value))


class Executor:
    """Abstract backend that decides *how* a shell script or file transfer runs.

    This is intentionally narrow: every stage in TeamFactory ultimately needs to
    (a) run a bash script somewhere and read its combined output, and (b) move a
    file between the orchestrator host and wherever the work happens. Separating
    this from "which container runtime" (docker/podman/...) keeps the two
    decisions orthogonal.
    """

    name = "executor"

    def run(
        self,
        script: str,
        *,
        timeout: int | None = None,
        stdin: str | None = None,
        merge_stderr: bool = True,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        raise NotImplementedError

    def fetch(self, remote: str, local: str | Path, *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        raise NotImplementedError

    def push(self, local: str | Path, remote: str, *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        raise NotImplementedError


class LocalExecutor(Executor):
    """Single-machine backend: 'remote' paths are just local paths.

    Scripts run in a local bash; file transfers are local copies. This is what
    makes TeamFactory usable on one box with no SSH and no password file.
    """

    name = "local"

    def run(
        self,
        script: str,
        *,
        timeout: int | None = None,
        stdin: str | None = None,
        merge_stderr: bool = True,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        stderr = subprocess.STDOUT if merge_stderr else subprocess.PIPE
        # Secrets are passed through the child's environment, never through the
        # script text or argv, so they cannot leak via `ps`.
        proc_env = {**os.environ, **env} if env else None
        return subprocess.run(
            ["bash", "-c", script],
            input=stdin,
            text=True,
            stdout=subprocess.PIPE,
            stderr=stderr,
            timeout=timeout,
            env=proc_env,
        )

    def fetch(self, remote: str, local: str | Path, *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        return self._copy(remote, local, timeout=timeout)

    def push(self, local: str | Path, remote: str, *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        return self._copy(local, remote, timeout=timeout)

    @staticmethod
    def _copy(src: str | Path, dst: str | Path, *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        return subprocess.run(
            ["cp", "-a", str(src), str(dst)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )


class SshExecutor(Executor):
    """Remote backend over SSH. Uses key-based auth by default and only falls
    back to sshpass when a password is actually available, so it works on hosts
    that do not have sshpass installed.
    """

    name = "ssh"

    def __init__(self, args: Any) -> None:
        self.args = args
        self._use_sshpass = self._sshpass_available()

    def _sshpass_available(self) -> bool:
        pass_file = getattr(self.args, "ssh_pass_file", "") or ""
        if os.environ.get("SSHPASS"):
            return True
        if pass_file and Path(pass_file).exists():
            try:
                os.environ["SSHPASS"] = Path(pass_file).read_text(encoding="utf-8").strip()
                return True
            except OSError:
                return False
        return False

    def _ssh_prefix(self) -> list[str]:
        base = [
            "ssh",
            "-p",
            str(self.args.ssh_port),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            f"ConnectTimeout={self.args.ssh_connect_timeout}",
            f"{self.args.remote_user}@{self.args.remote_host}",
        ]
        return (["sshpass", "-e"] + base) if self._use_sshpass else base

    def _scp_prefix(self) -> list[str]:
        base = [
            "scp",
            "-P",
            str(self.args.ssh_port),
            "-o",
            "StrictHostKeyChecking=no",
        ]
        return (["sshpass", "-e"] + base) if self._use_sshpass else base

    def run(
        self,
        script: str,
        *,
        timeout: int | None = None,
        stdin: str | None = None,
        merge_stderr: bool = True,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        stderr = subprocess.STDOUT if merge_stderr else subprocess.PIPE
        # A plain SSH channel cannot forward arbitrary env vars unless the server
        # opts in, so any requested env is prepended as `export` lines. Callers
        # that carry secrets should prefer the local executor; over SSH these
        # end up in the remote command string.
        full_script = script
        if env:
            exports = "\n".join(f"export {k}={q(v)}" for k, v in env.items())
            full_script = f"{exports}\n{script}"
        return subprocess.run(
            self._ssh_prefix() + [full_script],
            input=stdin,
            text=True,
            stdout=subprocess.PIPE,
            stderr=stderr,
            timeout=timeout,
        )

    def fetch(self, remote: str, local: str | Path, *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        target = f"{self.args.remote_user}@{self.args.remote_host}:{remote}"
        return subprocess.run(
            self._scp_prefix() + [target, str(local)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )

    def push(self, local: str | Path, remote: str, *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        target = f"{self.args.remote_user}@{self.args.remote_host}:{remote}"
        return subprocess.run(
            self._scp_prefix() + [str(local), target],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )


def build_executor(args: Any) -> Executor:
    kind = str(getattr(args, "executor", "ssh") or "ssh").strip().lower()
    if kind == "local":
        return LocalExecutor()
    if kind == "ssh":
        return SshExecutor(args)
    raise ValueError(f"unknown executor backend: {kind!r} (expected 'local' or 'ssh')")
