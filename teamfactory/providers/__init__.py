from __future__ import annotations

from teamfactory.providers.deepseek_agent import DeepSeekAgentProvider
from teamfactory.providers.remote_claude import Provider, RemoteClaudeCodeProvider

__all__ = ["Provider", "RemoteClaudeCodeProvider", "DeepSeekAgentProvider", "build_provider"]


def build_provider(args) -> Provider:
    """Select the model backend. 'offline' short-circuits the model call and is
    handled directly inside the stages; this factory only builds the real
    provider used when a model endpoint is available.
    """
    kind = str(getattr(args, "provider", "remote_claude") or "remote_claude").strip().lower()
    if kind in {"remote_claude", "claude"}:
        return RemoteClaudeCodeProvider(args)
    if kind == "deepseek":
        return DeepSeekAgentProvider(args)
    raise ValueError(f"unknown provider backend: {kind!r}")
