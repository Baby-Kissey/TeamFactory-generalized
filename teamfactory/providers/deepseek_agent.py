from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from typing import Any

from teamfactory.artifacts import append_jsonl
from teamfactory.executors import q
from teamfactory.providers.remote_claude import Provider
from teamfactory.remote import get_executor


DEFAULT_MAX_STEPS = 80
DEFAULT_BASH_TIMEOUT = 900
TOOL_OUTPUT_LIMIT = 6000
HISTORY_CHAR_BUDGET = 220_000
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
# DeepSeek caps a single completion at 8K tokens, so any tool call whose arguments
# would exceed roughly 30K characters is cut off mid-JSON and arrives unparseable.
# Files bigger than that must be written across several append calls.
MAX_TOKENS = 8192
SAFE_CHUNK_CHARS = 8000
# An agent that cannot see its own step budget grinds until the harness kills it,
# which throws away both the time spent and whatever it had learned about why the
# repo is hard. Warn it early enough to still write a diagnosis, and again at the
# last moment.
BUDGET_WARN_AT = 12
BUDGET_FINAL_AT = 3


def chat_url(api_base: str) -> str:
    base = api_base.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": (
                "Run a bash command on the Linux host. The working directory is the task "
                "directory unless you cd elsewhere. Docker is available. Output is the "
                "combined stdout+stderr, truncated in the middle if very long."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The bash command to run."},
                    "timeout": {
                        "type": "integer",
                        "description": f"Seconds before the command is killed (default {DEFAULT_BASH_TIMEOUT}).",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 text file and return its contents.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Absolute or task-relative path."}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Write text to a file, creating parent directories. "
                f"A single call cannot carry more than about {SAFE_CHUNK_CHARS} characters of content, "
                "because the model's own reply is length-capped and longer arguments get cut off. "
                "For a long file, make the first call with append=false and every following call with "
                "append=true, splitting the content at section boundaries."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute or task-relative path."},
                    "content": {
                        "type": "string",
                        "description": f"Chunk of file contents, at most ~{SAFE_CHUNK_CHARS} characters.",
                    },
                    "append": {
                        "type": "boolean",
                        "description": "Append to the file instead of overwriting it. Default false.",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
]


def truncate(text: str, limit: int = TOOL_OUTPUT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    dropped = len(text) - limit
    return f"{text[:head]}\n\n...[{dropped} chars truncated]...\n\n{text[-tail:]}"


# Told only to "wrap up and explain the blocker", the model writes an excellent
# diagnosis -- in prose, which the stage cannot parse, so the diagnosis is thrown
# away. Giving up still has to be done in the task's output format.
JSON_ONLY = (
    "Your reply must be ONLY the single JSON object your task specified, in exactly that shape, "
    "with the failure status and the blocker written into its `notes` field. No prose, no "
    "explanation outside the JSON, no markdown fences. A diagnosis that is not valid JSON is "
    "discarded by the pipeline and helps nobody."
)


def budget_notice(remaining: int, final: bool) -> str:
    if final:
        return (
            f"STEP BUDGET: only {remaining} steps remain. Stop all work now -- no more tool calls. "
            "If the goal was not reached, give up cleanly: a precise diagnosis of why this "
            "repository could not be solved is a useful result, running out of steps is not.\n\n"
            + JSON_ONLY
        )
    return (
        f"STEP BUDGET: {remaining} of your steps remain. Take stock: if you are not clearly close "
        "to a passing test run, do not start another build/test cycle you cannot finish. Wrap up "
        "now and name the exact blocker (for example: the test suite requires an interactive TTY, "
        "or the tests pin a dependency version that no longer builds). Only keep working if you "
        "expect to finish within the remaining steps.\n\n" + JSON_ONLY
    )


def system_prompt(cwd: str, proxy_url: str, note: str = "") -> str:
    lines = [
        "You are an autonomous engineering agent running on a Linux host with Docker.",
        f"Your task directory is {cwd}; bash commands start there.",
        "Use the bash, read_file and write_file tools to do real work. Never claim a command",
        "succeeded without actually running it.",
        "",
        f"LENGTH LIMIT: one reply of yours cannot exceed {MAX_TOKENS} tokens (~{SAFE_CHUNK_CHARS * 4} characters),",
        "and that budget covers the arguments of your tool calls. A write_file call carrying a whole",
        "long document will therefore be cut off mid-JSON and fail. Whenever a file may exceed",
        f"~{SAFE_CHUNK_CHARS} characters, build it up across several calls: the first with append=false,",
        "each later one with append=true, splitting on section boundaries. Do not use bash heredocs to",
        "work around this -- write_file with append is the reliable path.",
        "If a document has a required set of sections, write every section, then read the file back and",
        "verify each required heading is present before you finish.",
        "",
        "When you are completely finished, reply with the final JSON object and NOTHING else:",
        "no tool calls, no prose, no markdown fences.",
    ]
    if proxy_url:
        lines[3:3] = [
            "",
            "NETWORK: this host reaches the internet only through an HTTP proxy.",
            f"http_proxy/https_proxy are already exported as {proxy_url} for your bash commands,",
            "so git clone and pip work directly.",
            "Inside Docker the proxy lives on the host loopback, so containers only reach it with",
            "the host network namespace. ALWAYS pass --network=host to `docker build` and to any",
            "`docker run` that installs packages, e.g.:",
            "  docker build --network=host -t IMAGE .",
            "  docker run --rm --network=host IMAGE python -m pytest -q",
            "The proxy is injected into containers automatically; do not hardcode proxy settings",
            "into the Dockerfile.",
        ]
    if note:
        lines += ["", note.strip()]
    return "\n".join(lines)


class DeepSeekAgentProvider(Provider):
    """OpenAI-compatible function-calling agent loop.

    Claude Code supplied its own tool loop; DeepSeek speaks the OpenAI wire format
    and has none, so this drives the loop: the model emits tool calls, we execute
    them through the configured executor (local bash on the build host, or SSH),
    and feed results back until it answers with plain text.
    """

    name = "deepseek"

    def __init__(self, args: Any) -> None:
        self.args = args

    def api_key(self) -> str:
        token = str(getattr(self.args, "api_key", "") or "").strip()
        if not token:
            raise RuntimeError("missing --api-key (or TEAMFACTORY_API_KEY) for the deepseek provider")
        return token

    def tool_env(self) -> dict[str, str]:
        proxy = str(getattr(self.args, "proxy_url", "") or "").strip()
        if not proxy:
            return {}
        return {
            "http_proxy": proxy,
            "https_proxy": proxy,
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "no_proxy": "localhost,127.0.0.1",
            "NO_PROXY": "localhost,127.0.0.1",
        }

    def call_model(self, messages: list[dict[str, Any]], *, allow_tools: bool = True) -> dict[str, Any]:
        # Asking the model to stop working does not stop it -- it keeps calling tools
        # until the harness kills it, and we get no diagnosis. Withdrawing the tools
        # does stop it: with tool_choice="none" the only move left is to answer.
        body: dict[str, Any] = {
            "model": str(self.args.model),
            "messages": messages,
            "max_tokens": MAX_TOKENS,
        }
        if allow_tools:
            body["tools"] = TOOLS
            body["tool_choice"] = "auto"
        else:
            body["tools"] = TOOLS
            body["tool_choice"] = "none"
        attempts = max(1, int(getattr(self.args, "claude_max_retries", 5) or 5))
        delay = 2.0
        last_error: Exception | None = None
        for attempt in range(attempts):
            # Rebuilt per attempt: a Request that already failed carries state that
            # urlopen will not reset.
            request = urllib.request.Request(
                chat_url(str(self.args.api_base)),
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key()}",
                    # The proxy tunnel drops idle keep-alive sockets, which surfaces as
                    # RemoteDisconnected on the *next* request. A fresh connection each
                    # time trades a little latency for not losing an hour of agent work.
                    "Connection": "close",
                },
                method="POST",
            )
            try:
                # A dead proxy socket blocks reads until this timeout fires, so keep
                # it short: 600s meant a single dropped keep-alive stalled the agent
                # for ten minutes before the retry (with a fresh Connection: close
                # socket) could recover. 180s detects the drop ~3x faster.
                http_timeout = int(getattr(self.args, "deepseek_http_timeout", 180) or 180)
                with urllib.request.urlopen(request, timeout=http_timeout) as response:
                    return json.loads(response.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[-1000:]
                last_error = RuntimeError(f"deepseek HTTP {exc.code}: {detail}")
                if exc.code not in RETRY_STATUSES:
                    raise last_error from exc
            # RemoteDisconnected is an HTTPException *and* a ConnectionResetError, and
            # urlopen lets it through unwrapped, so URLError alone does not catch it.
            except (http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
                last_error = RuntimeError(f"deepseek request failed: {exc!r}")
            if attempt < attempts - 1:
                time.sleep(min(delay, 30.0))
                delay *= 2
        raise last_error or RuntimeError("deepseek request failed")

    def exec_tool(self, name: str, arguments: dict[str, Any], cwd: str) -> str:
        executor = get_executor(self.args)
        env = self.tool_env()
        if name == "bash":
            command = str(arguments.get("command") or "").strip()
            if not command:
                return "error: empty command"
            timeout = int(arguments.get("timeout") or DEFAULT_BASH_TIMEOUT)
            script = f"mkdir -p {q(cwd)}\ncd {q(cwd)}\n{command}"
            try:
                proc = executor.run(script, timeout=timeout, env=env)
            except Exception as exc:  # timeout kills the command, not the run
                return f"error: command failed to complete: {exc!r}"
            output = truncate(proc.stdout or "")
            return f"exit_code: {proc.returncode}\n{output}" if output else f"exit_code: {proc.returncode}\n(no output)"
        if name == "read_file":
            path = str(arguments.get("path") or "").strip()
            if not path:
                return "error: empty path"
            proc = executor.run(f"cd {q(cwd)}\ncat -- {q(path)}", timeout=120, env=env)
            if proc.returncode != 0:
                return f"error: could not read {path}\n{truncate(proc.stdout or '')}"
            return truncate(proc.stdout or "")
        if name == "write_file":
            path = str(arguments.get("path") or "").strip()
            content = str(arguments.get("content") or "")
            append = bool(arguments.get("append"))
            if not path:
                return "error: empty path"
            # Content travels on stdin, so no quoting or heredoc delimiter can corrupt it.
            redirect = ">>" if append else ">"
            script = f"cd {q(cwd)}\nmkdir -p \"$(dirname -- {q(path)})\"\ncat {redirect} {q(path)}"
            proc = executor.run(script, timeout=120, stdin=content, env=env)
            if proc.returncode != 0:
                return f"error: could not write {path}\n{truncate(proc.stdout or '')}"
            verb = "appended" if append else "wrote"
            size = executor.run(f"cd {q(cwd)}\nwc -c < {q(path)}", timeout=60, env=env)
            total = (size.stdout or "").strip() or "?"
            return f"{verb} {len(content)} chars to {path} (file is now {total} bytes)"
        return f"error: unknown tool {name!r}"

    def trim(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop the oldest tool results once history outgrows the context window.

        The system prompt, the task, and the most recent exchanges are what the
        model actually needs; stale build logs are the first thing to go. An
        assistant message with tool_calls must keep its matching tool replies, so
        pairs are dropped together from the front.
        """
        while sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) > HISTORY_CHAR_BUDGET:
            cut = next(
                (i for i, m in enumerate(messages) if i >= 2 and m.get("role") == "assistant" and m.get("tool_calls")),
                None,
            )
            if cut is None:
                break
            end = cut + 1
            while end < len(messages) and messages[end].get("role") == "tool":
                end += 1
            del messages[cut:end]
        return messages

    def run(self, prompt: str, *, task_id: str, phase: str, cwd: str) -> dict[str, Any]:
        proxy = str(getattr(self.args, "proxy_url", "") or "").strip()
        max_steps = int(getattr(self.args, "max_agent_steps", DEFAULT_MAX_STEPS) or DEFAULT_MAX_STEPS)
        deadline = time.time() + int(self.args.agent_timeout)
        started = time.time()

        append_jsonl(
            self.args.trajectory_output,
            {
                "record_type": "deepseek_started",
                "phase": phase,
                "task_id": task_id,
                "model": str(self.args.model),
                "cwd": cwd,
                "timestamp": int(started),
            },
        )

        note = str(getattr(self.args, "agent_note", "") or "")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt(cwd, proxy, note)},
            {"role": "user", "content": prompt},
        ]
        final_response = ""
        steps = 0
        tool_calls_made = 0
        usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        status = "completed"
        error = ""
        warned: set[int] = set()

        try:
            for steps in range(1, max_steps + 1):
                if time.time() > deadline:
                    raise TimeoutError(f"agent exceeded --agent-timeout ({self.args.agent_timeout}s)")

                remaining = max_steps - steps + 1
                for threshold in (BUDGET_WARN_AT, BUDGET_FINAL_AT):
                    if remaining <= threshold and threshold not in warned:
                        warned.add(threshold)
                        messages.append(
                            {"role": "user", "content": budget_notice(remaining, threshold == BUDGET_FINAL_AT)}
                        )
                        append_jsonl(
                            self.args.trajectory_output,
                            {
                                "record_type": "deepseek_budget_notice",
                                "phase": phase,
                                "task_id": task_id,
                                "step": steps,
                                "remaining": remaining,
                                "final": threshold == BUDGET_FINAL_AT,
                                "timestamp": int(time.time()),
                            },
                        )

                # Inside the final window the tools are withdrawn, so the model has to
                # answer instead of starting another build it cannot finish.
                data = self.call_model(self.trim(messages), allow_tools=remaining > BUDGET_FINAL_AT)
                for key in usage_total:
                    usage_total[key] += int((data.get("usage") or {}).get(key) or 0)
                choice = (data.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                calls = message.get("tool_calls") or []

                # The API rejects history with a null content field.
                messages.append(
                    {
                        "role": "assistant",
                        "content": message.get("content") or "",
                        **({"tool_calls": calls} if calls else {}),
                    }
                )

                if not calls:
                    final_response = str(message.get("content") or "").strip()
                    break

                for call in calls:
                    function = call.get("function") or {}
                    tool_name = str(function.get("name") or "")
                    raw_args = function.get("arguments") or "{}"
                    try:
                        parsed = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except json.JSONDecodeError:
                        # Almost always a length cap, not a formatting mistake: the reply
                        # ran out of tokens mid-JSON. Say so, or the model just retries the
                        # same oversized call or improvises a fragile shell workaround.
                        result = (
                            f"error: your tool call arguments were cut off after {len(raw_args)} characters "
                            f"and could not be parsed as JSON. This means the call was too large for one reply "
                            f"(the cap is {MAX_TOKENS} tokens). Do NOT retry the same call. Instead split the "
                            f"content into chunks of at most {SAFE_CHUNK_CHARS} characters: call write_file once "
                            f"with append=false, then call it again for each remaining chunk with append=true."
                        )
                    else:
                        result = self.exec_tool(tool_name, parsed, cwd)
                    tool_calls_made += 1

                    append_jsonl(
                        self.args.trajectory_output,
                        {
                            "record_type": "deepseek_tool_call",
                            "phase": phase,
                            "task_id": task_id,
                            "step": steps,
                            "tool": tool_name,
                            "arguments": raw_args if isinstance(raw_args, str) else json.dumps(raw_args),
                            "result": result[:4000],
                            "timestamp": int(time.time()),
                        },
                    )
                    messages.append(
                        {"role": "tool", "tool_call_id": call.get("id"), "content": result}
                    )
            else:
                # The budget is gone. Rather than throw away everything the agent
                # learned, take one last turn with the tools withdrawn: it can only
                # answer, and a stated blocker ("the tests need a TTY") is a far more
                # useful artifact than "hit the step limit".
                messages.append({"role": "user", "content": budget_notice(0, final=True)})
                data = self.call_model(self.trim(messages), allow_tools=False)
                message = (data.get("choices") or [{}])[0].get("message") or {}
                for key in usage_total:
                    usage_total[key] += int((data.get("usage") or {}).get(key) or 0)
                final_response = str(message.get("content") or "").strip()
                append_jsonl(
                    self.args.trajectory_output,
                    {
                        "record_type": "deepseek_forced_final",
                        "phase": phase,
                        "task_id": task_id,
                        "steps": steps,
                        "salvaged": bool(final_response),
                        "timestamp": int(time.time()),
                    },
                )
                if not final_response:
                    raise RuntimeError(f"agent hit the {max_steps}-step limit and produced no final answer")
        except Exception as exc:
            status = "failed"
            error = repr(exc)

        row = {
            "record_type": "deepseek_summary",
            "phase": phase,
            "task_id": task_id,
            "model": str(self.args.model),
            "cwd": cwd,
            "status": status,
            "returncode": 0 if status == "completed" else 1,
            "duration_ms": int((time.time() - started) * 1000),
            "steps": steps,
            "tool_calls": tool_calls_made,
            "usage": usage_total,
            "error": error,
            "final_response": final_response,
            "timestamp": int(time.time()),
        }
        append_jsonl(self.args.trajectory_output, row)
        if status != "completed":
            raise RuntimeError(f"deepseek agent failed: {error}")
        if not final_response:
            raise RuntimeError("deepseek agent returned an empty final response")
        return row
