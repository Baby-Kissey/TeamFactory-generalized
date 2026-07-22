"""LanguageAdapter: the one place a language's assumptions are allowed to live.

The pipeline used to hardcode "the language is Python" in half a dozen unrelated
files -- the AST scanner ``import ast``, the ``test_*.py`` naming rule (copied four
times with small differences), the pytest output regex, the ``python:3.11-slim``
base image, the literal ``"python"`` dataset tag. Adding a second language meant
editing all of them; a bug in one copy of the test-file rule could not be fixed in
the others. This interface collects every such assumption behind one seam.

Per the design doc (§3.1): implement exactly the one adapter the corpus needs
today (Python), leave the interface so a second language is *new code, not edited
core code*. Do not write a second implementation before there is a real non-Python
repo to justify it.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class TestReport:
    """A framework-agnostic view of a test run's outcome.

    ``collected`` is the framework's own reported collection count when it prints
    one (pytest's ``collected N items``); ``None`` means it never said. ``total`` is
    what was actually observed as pass/fail/error lines.
    """

    passed: int = 0
    failed: int = 0
    errors: int = 0
    collected: int | None = None

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.errors


@runtime_checkable
class LanguageAdapter(Protocol):
    """Everything the pipeline needs to know that is language-specific.

    Deterministic and side-effect free except where a method obviously reads the
    repo tree (the ``infer_*`` family and nothing else). Kept narrow on purpose:
    each method replaces a spot where a language assumption was previously inlined.
    """

    language: str

    # -- deterministic AST inventory (runs inside a container; see scanner_image)
    def scanner_code(self) -> str:
        """Source of a standalone, stdlib-only scanner emitting the AST payload."""

    def scanner_image(self) -> str:
        """Container image the scanner runs in (needs a modern interpreter)."""

    # -- test/layout conventions (were copied across four files)
    def is_test_path(self, path: str) -> bool: ...

    def test_root_for(self, path: str) -> str: ...

    def infer_package_files(self, root: Path, env_spec: dict[str, Any]) -> list[str]: ...

    def infer_test_files(self, root: Path, env_spec: dict[str, Any], stage2_payload: dict[str, Any]) -> list[str]: ...

    def infer_fixture_files(self, root: Path, env_spec: dict[str, Any]) -> list[str]: ...

    # -- results + environment defaults
    def parse_test_output(self, text: str) -> TestReport:
        """Parse a raw test log into a framework-agnostic report."""

    def default_base_image(self) -> str:
        """Fallback base image when the agent did not choose one."""

    def dataset_tags(self, project_name: str) -> list[str]:
        """Harbor ``task.toml`` tags for an instance in this language."""
