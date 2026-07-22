"""Deterministic repository profiler -- the "画像" of design doc §2.

Answers one question before any agent burns time: *what kind of repository is
this?* It never fixes anything; it reads files and greps for features so the
pipeline can see a repo's shape (language, test framework, what the tests need to
run) and route on it -- above all, so a repo whose tests are bound to a TTY, a GPU,
or a network service is recognized *before* an agent spends 35 minutes discovering
it by hitting a wall (the PyInquirer case in §2.3).

This module is deliberately standalone and stdlib-only (no ``teamfactory`` imports)
for two reasons: it can be shipped to the docker host and run with a bare
``python3`` against a shallow clone, exactly like the AST scanner; and it can be
imported and unit-tested locally against fixture directories. Its ``__main__``
mirrors the scanner's: ``python3 profile_probe.py <repo_root> <out.json>``.

Kept **Python 3.6-compatible on purpose** (no ``from __future__ import annotations``,
no PEP 585/604 generics in evaluated positions): the executor target may ship an
old system ``python3`` (an old system python is 3.6.9), and this must run there.

The profile only sets the *default* route. An agent may still override it -- a
``hard`` repo it turns out can run headless is not lost, just not on the fast path.
"""
import json
import re
import sys
from pathlib import Path

PROFILE_SCHEMA = "teamfactory.profile.v1"

IGNORED_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".venv", "venv", "env", "build", "dist", "node_modules",
}

# feature -> regexes searched in test/source text. Deliberately conservative:
# a false "hard" only costs one extra probe, but a missed TTY need costs 35 min.
TTY_PATTERNS = [r"\bptyprocess\b", r"\bpexpect\b", r"\bimport pty\b", r"\bimport termios\b",
                r"\bos\.openpty\b", r"\bpty\.(spawn|openpty|fork)\b", r"\btermios\.", r"\bfcntl\.ioctl\b"]
GPU_PATTERNS = [r"\btorch\.cuda\b", r"\.cuda\(", r"\bcupy\b", r"\bpycuda\b", r"\bpynvml\b",
                r"\bnvidia-smi\b", r"\btensorflow-gpu\b"]
NETWORK_IMPORT_PATTERNS = [r"\bimport requests\b", r"\bfrom requests\b", r"\bimport httpx\b",
                           r"\bimport aiohttp\b", r"\bimport urllib3\b", r"\bimport socket\b",
                           r"\bhttp[s]?://(?!localhost|127\.0\.0\.1)"]
# service -> regexes; a hit names an external dependency the tests likely touch.
SERVICE_PATTERNS = {
    "redis": [r"\bimport redis\b", r"\bredis\.Redis\b"],
    "postgres": [r"\bpsycopg2\b", r"\bpsycopg\b", r"\basyncpg\b"],
    "mysql": [r"\bpymysql\b", r"\bMySQLdb\b"],
    "mongodb": [r"\bpymongo\b", r"\bmongomock\b"],
    "docker": [r"\bimport docker\b", r"\bdocker\.from_env\b"],
    "kafka": [r"\bkafka\b"],
    "rabbitmq": [r"\bpika\b", r"\bamqp\b"],
}


def _rel_parts(path, root):
    return list(path.relative_to(root).parts)


def _is_ignored(path, root):
    return any(part in IGNORED_DIRS for part in _rel_parts(path, root))


def _is_test_rel(rel):
    parts = rel.replace("\\", "/").split("/")
    name = parts[-1]
    return (
        "tests" in parts or "test" in parts
        or name.startswith("test_") or name.endswith("_test.py")
        or name == "tests.py" or name == "conftest.py"
    )


def _read(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _any(patterns, text):
    return any(re.search(p, text) for p in patterns)


def detect_language_ecosystem(root):
    """Return (language, ecosystem) from the manifest files present. Python-first."""
    def has(name):
        return (root / name).is_file()
    if has("Cargo.toml"):
        return "rust", "cargo"
    if has("go.mod"):
        return "go", "gomod"
    if has("package.json") and not any(has(n) for n in ("pyproject.toml", "setup.py", "setup.cfg")):
        return "javascript", "npm"
    if has("Pipfile"):
        return "python", "pipenv"
    if has("environment.yml") or has("environment.yaml"):
        return "python", "conda"
    if has("pyproject.toml"):
        text = _read(root / "pyproject.toml")
        if "[tool.poetry]" in text:
            return "python", "poetry"
        return "python", "pip"
    if any(has(n) for n in ("setup.py", "setup.cfg", "requirements.txt", "requirements-dev.txt", "tox.ini", "pytest.ini")):
        return "python", "pip"
    # Fall back to whichever language has the most source files.
    py = sum(1 for p in root.rglob("*.py") if not _is_ignored(p, root))
    if py:
        return "python", "pip"
    return "unknown", "unknown"


def detect_test_framework(root, test_texts, dep_text):
    joined = "\n".join(test_texts)
    if "pytest" in dep_text or re.search(r"\bimport pytest\b|\bfrom pytest\b", joined) or (root / "conftest.py").exists():
        return "pytest"
    if re.search(r"\bimport unittest\b|\bfrom unittest\b", joined):
        return "unittest"
    if "nose" in dep_text or re.search(r"\bimport nose\b", joined):
        return "nose"
    # Python repos with tests but no explicit marker default to pytest (the
    # runner the pipeline uses); non-python -> unknown.
    return "pytest" if joined.strip() else "unknown"


def collect_dep_text(root):
    parts = []
    for name in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
                 "requirements-dev.txt", "tox.ini", "Pipfile", "environment.yml"):
        p = root / name
        if p.is_file():
            parts.append(_read(p))
    return "\n".join(parts)


def detect_system_packages(root):
    """apt-get/apk packages named in CI workflows or a Dockerfile."""
    found = set()
    texts = []
    wf = root / ".github" / "workflows"
    if wf.is_dir():
        for p in wf.rglob("*.y*ml"):
            texts.append(_read(p))
    for name in ("Dockerfile", "dockerfile"):
        if (root / name).is_file():
            texts.append(_read(root / name))
    for text in texts:
        for match in re.finditer(r"(?:apt-get|apt|apk add)\s+(?:install\s+)?(?:-[\w-]+\s+)*([^\n&|]+)", text):
            for token in match.group(1).split():
                token = token.strip()
                if token and not token.startswith("-") and re.match(r"^[a-z0-9][a-z0-9.+-]*$", token) and token not in {"update", "install", "add", "y", "yes"}:
                    found.add(token)
    return sorted(found)


def gather_evidence(root):
    """Walk the repo once; collect the raw signals classification needs."""
    file_count = 0
    loc = 0
    test_files = []
    impl_texts = []
    test_texts = []
    test_cases_est = 0
    for path in root.rglob("*"):
        if not path.is_file() or _is_ignored(path, root):
            continue
        file_count += 1
        rel = path.relative_to(root).as_posix()
        if not path.suffix == ".py":
            continue
        text = _read(path)
        loc += text.count("\n") + 1
        if _is_test_rel(rel):
            test_files.append(rel)
            test_texts.append(text)
            test_cases_est += len(re.findall(r"^\s*(?:async\s+)?def\s+test\w*\s*\(", text, re.M))
        else:
            impl_texts.append(text)
    return {
        "file_count": file_count,
        "loc": loc,
        "test_files": sorted(test_files),
        "test_cases_est": test_cases_est,
        "dep_text": collect_dep_text(root),
        "system_packages": detect_system_packages(root),
        "_test_texts": test_texts,
        "_impl_texts": impl_texts,
    }


def classify(root, evidence, supported_languages=("python",)):
    """Turn raw evidence into a routable profile. Pure given evidence + root manifests."""
    language, ecosystem = detect_language_ecosystem(root)
    test_texts = evidence["_test_texts"]
    all_test_text = "\n".join(test_texts)
    framework = detect_test_framework(root, test_texts, evidence["dep_text"])
    has_tests = bool(evidence["test_files"])

    tty = _any(TTY_PATTERNS, all_test_text) or _any(TTY_PATTERNS, evidence["dep_text"])
    gpu = _any(GPU_PATTERNS, all_test_text) or _any(GPU_PATTERNS, "\n".join(evidence["_impl_texts"])) or _any(GPU_PATTERNS, evidence["dep_text"])
    network = _any(NETWORK_IMPORT_PATTERNS, all_test_text)
    services = sorted(name for name, pats in SERVICE_PATTERNS.items() if _any(pats, all_test_text) or _any(pats, evidence["dep_text"]))
    system_packages = evidence["system_packages"]

    runtime_needs = {
        "tty": tty,
        "gpu": gpu,
        "network": network,
        "external_services": services,
        "system_packages": system_packages,
    }

    # Suitability, most decisive checks first. The language-support check comes
    # before ``has_tests`` on purpose: for an unsupported language the probe cannot
    # even see the tests (it only scans .py), so "no tests" would be a false signal
    # -- such a repo is ``hard`` (no adapter), not ``unsuitable``.
    if language not in supported_languages:
        suitability, reason = "hard", "no LanguageAdapter for %r yet (implemented: %s)" % (language, list(supported_languages))
    elif not has_tests:
        suitability, reason = "unsuitable", "no tests found: nothing to verify a generated solution against"
    elif tty:
        suitability, reason = "hard", "tests bind to a pseudo-terminal (pty/pexpect/termios); need a TTY wrapper or they will hang"
    elif gpu:
        suitability, reason = "hard", "tests appear to need a GPU (cuda); route to a GPU lane or expect skips/failures"
    elif services:
        suitability, reason = "hard", "tests appear to need external services: %s" % services
    elif network:
        suitability, reason = "hard", "tests appear to make live network calls; may be flaky without mocking or --network=host"
    elif system_packages:
        suitability, reason = "hard", "needs system packages via apt: %s" % system_packages[:8]
    else:
        suitability, reason = "good", "standard %s %s repo, headless-testable" % (ecosystem, framework)

    return {
        "schema_version": PROFILE_SCHEMA,
        "language": language,
        "ecosystem": ecosystem,
        "test_framework": framework,
        "has_tests": has_tests,
        "runtime_needs": runtime_needs,
        "size": {
            "files": evidence["file_count"],
            "loc": evidence["loc"],
            "test_cases_est": evidence["test_cases_est"],
        },
        "suitability": suitability,
        "suitability_reason": reason,
    }


def profile_repo(root, supported_languages=("python",)):
    root = Path(root)
    evidence = gather_evidence(root)
    profile = classify(root, evidence, supported_languages)
    # Drop the bulky raw text out of the persisted evidence.
    profile["evidence"] = dict((k, v) for k, v in evidence.items() if not k.startswith("_"))
    return profile


def main():
    root = Path(sys.argv[1]).resolve()
    output = Path(sys.argv[2]).resolve()
    supported = tuple(sys.argv[3].split(",")) if len(sys.argv) > 3 and sys.argv[3].strip() else ("python",)
    output.write_text(json.dumps(profile_repo(root, supported), ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
