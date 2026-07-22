from __future__ import annotations

import json
import time
from typing import Any

from teamfactory.artifacts import append_jsonl
from teamfactory.remote import get_executor, prepare_sshpass, q


def strip_v1(api_base: str) -> str:
    base = api_base.rstrip("/")
    return base[:-3].rstrip("/") if base.endswith("/v1") else base


def final_text_from_stdout(stdout: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract the agent's final answer from a stream-json transcript.

    Only ``type == "result"`` events carry the final answer. Earlier
    ``assistant`` events are intermediate turns (tool calls, thinking) and must
    NOT be concatenated into the final text, or a stray JSON blob from a middle
    turn can be mistaken for the agent's structured output.
    """
    events: list[dict[str, Any]] = []
    result_parts: list[str] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line.strip())
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        events.append(event)
        if event.get("type") != "result":
            continue
        value = event.get("result") or event.get("content") or event.get("message")
        if isinstance(value, str):
            result_parts.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    result_parts.append(item["text"])
        elif isinstance(value, dict):
            content = value.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        result_parts.append(item["text"])
    return ("\n".join(result_parts).strip() if result_parts else stdout.strip()), events


class Provider:
    """Common interface: run one agent turn and return a summary row."""

    name = "provider"

    def run(self, prompt: str, *, task_id: str, phase: str, cwd: str) -> dict[str, Any]:
        raise NotImplementedError


class RemoteClaudeCodeProvider(Provider):
    name = "remote_claude"

    def __init__(self, args: Any) -> None:
        self.args = args

    def sidecar_token(self) -> str:
        token = str(self.args.api_key or "").strip()
        if not token:
            raise RuntimeError("missing --api-key for Claude Code sidecar")
        return token

    def run(self, prompt: str, *, task_id: str, phase: str, cwd: str) -> dict[str, Any]:
        api_base = strip_v1(str(self.args.api_base))
        token = self.sidecar_token()
        claude_bin = str(self.args.claude_bin)
        cmd = [
            q(claude_bin),
            "--print",
            "--bare",
            "--no-session-persistence",
            "--permission-mode",
            "bypassPermissions",
            "--add-dir",
            q(cwd),
            "--tools",
            q("Bash,Read,Write"),
            "--model",
            q(self.args.model),
            "--input-format",
            "text",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        for extra in self.args.claude_extra_arg or []:
            cmd.append(q(str(extra)))
        # Secrets and model config travel through the executor's environment, not
        # the script text, so they never appear in argv.
        env = {
            "ANTHROPIC_BASE_URL": api_base,
            "ANTHROPIC_API_KEY": token,
            "ANTHROPIC_AUTH_TOKEN": token,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": str(self.args.model),
            "ANTHROPIC_DEFAULT_SONNET_MODEL": str(self.args.model),
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": str(self.args.model),
            "ANTHROPIC_CUSTOM_MODEL_OPTION": str(self.args.model),
            "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME": f"{self.args.model} via sidecar",
            "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
            "API_TIMEOUT_MS": str(self.args.claude_api_timeout_ms),
            "CLAUDE_CODE_MAX_RETRIES": str(self.args.claude_max_retries),
            "CLAUDE_STREAM_IDLE_TIMEOUT_MS": str(self.args.claude_stream_idle_timeout_ms),
            "CLAUDE_ENABLE_STREAM_WATCHDOG": "1",
            "IS_SANDBOX": "1",
        }
        script = f"""
set -euo pipefail
mkdir -p {q(cwd)}
cd {q(cwd)}
{" ".join(cmd)}
"""
        started = time.time()
        append_jsonl(
            self.args.trajectory_output,
            {
                "record_type": "remote_claude_started",
                "phase": phase,
                "task_id": task_id,
                "model": self.args.model,
                "cwd": cwd,
                "remote_host": getattr(self.args, "remote_host", ""),
                "claude_bin": claude_bin,
                "timestamp": int(started),
            },
        )
        prepare_sshpass(self.args.ssh_pass_file)
        proc = get_executor(self.args).run(
            script,
            timeout=int(self.args.agent_timeout),
            stdin=prompt,
            merge_stderr=False,
            env=env,
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        final_response, events = final_text_from_stdout(stdout)
        for index, event in enumerate(events):
            append_jsonl(
                self.args.trajectory_output,
                {
                    "record_type": "remote_claude_event",
                    "phase": phase,
                    "task_id": task_id,
                    "item_index": index,
                    "item": event,
                    "timestamp": int(time.time()),
                },
            )
        row = {
            "record_type": "remote_claude_summary",
            "phase": phase,
            "task_id": task_id,
            "model": self.args.model,
            "cwd": cwd,
            "status": "completed" if proc.returncode == 0 else "failed",
            "returncode": proc.returncode,
            "duration_ms": int((time.time() - started) * 1000),
            "stdout_tail": stdout[-8000:],
            "stderr_tail": stderr[-4000:],
            "final_response": final_response,
            "timestamp": int(time.time()),
        }
        append_jsonl(self.args.trajectory_output, row)
        if proc.returncode != 0:
            raise RuntimeError(f"remote Claude failed rc={proc.returncode}: {stderr[-1000:] or stdout[-1000:]}")
        return row
