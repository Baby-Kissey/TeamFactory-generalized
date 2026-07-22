"""LanguageAdapter registry.

``get_adapter(language)`` is the only way the pipeline should reach language
assumptions. Adding a language = register one adapter here; no core stage changes.
Only Python is implemented today (§3.1: leave the seam, do not pre-build the
second implementation).
"""
from __future__ import annotations

from teamfactory.adapters.base import LanguageAdapter, TestReport
from teamfactory.adapters.python import PythonAdapter

__all__ = ["LanguageAdapter", "TestReport", "PythonAdapter", "get_adapter", "supported_languages"]

_ADAPTERS: dict[str, LanguageAdapter] = {
    PythonAdapter.language: PythonAdapter(),
}


def supported_languages() -> list[str]:
    return sorted(_ADAPTERS)


def get_adapter(language: str = "python") -> LanguageAdapter:
    adapter = _ADAPTERS.get((language or "python").strip().lower())
    if adapter is None:
        raise ValueError(
            f"no LanguageAdapter for language {language!r}; implemented: {supported_languages()}. "
            "Add one in teamfactory/adapters/ rather than editing core stages."
        )
    return adapter
