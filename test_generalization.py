"""Local, deterministic tests for the §2 generalization foundation.

No SSH, no docker, no model. Exercises the pieces that can be verified on any box:
the LanguageAdapter seam, the profile probe's classification, the conditional
graph routing, and capability parsing. Run: ``PYTHONPATH=. python test_generalization.py``
"""
from __future__ import annotations

import tempfile
import types
from pathlib import Path

FAILS: list[str] = []


def check(label: str, cond: bool) -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    if not cond:
        FAILS.append(label)


def mkrepo(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="tf_fix_"))
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


# ---------------------------------------------------------------- adapters
print("=== LanguageAdapter ===")
from teamfactory.adapters import get_adapter, supported_languages
from teamfactory.adapters.base import LanguageAdapter, TestReport
from teamfactory.adapters import python as pyadapter

ad = get_adapter("python")
check("get_adapter('python') satisfies the Protocol", isinstance(ad, LanguageAdapter))
check("get_adapter is case/space tolerant", get_adapter(" Python ").language == "python")
try:
    get_adapter("javascript")
    check("unknown language raises", False)
except ValueError:
    check("unknown language raises", True)
check("supported_languages is just python today", supported_languages() == ["python"])
check("dataset_tags carries the language + project", ad.dataset_tags("foo") == ["code-generation", "0-to-1", "teamfactory", "python", "foo"])
check("scanner_code is the stdlib ast scanner", "import ast" in ad.scanner_code() and "def scan(" in ad.scanner_code())

# moved helpers behave as before
check("is_test_path tests/", ad.is_test_path("pkg/tests/test_x.py") is True)
check("is_test_path non-test", ad.is_test_path("pkg/core.py") is False)
check("test_root_for collapses to tests dir", ad.test_root_for("a/tests/unit/test_x.py") == "a/tests")

r = mkrepo({"pyproject.toml": "[project]\nname='x'\n", "pkg/core.py": "x=1\n", "tests/test_a.py": "def test_a():\n    assert 1\n"})
pkgs = ad.infer_package_files(r, {})
check("infer_package_files finds pyproject.toml", "pyproject.toml" in pkgs)
tests = ad.infer_test_files(r, {}, {"python_files": ["tests/test_a.py", "pkg/core.py"]})
check("infer_test_files finds the test, not core", tests == ["tests/test_a.py"])

# parse_test_output twin of TEST_SH
rep = ad.parse_test_output("collected 7 items\n... 5 passed, 2 failed in 0.1s\n")
check("parse_test_output counts pass/fail", isinstance(rep, TestReport) and rep.passed == 5 and rep.failed == 2)
check("parse_test_output picks up collected", rep.collected == 7 and rep.total == 7)

# equivalence: adapter methods delegate to the module functions (single source)
check("adapter.is_test_path == module fn", ad.is_test_path("t/tests.py") == pyadapter.is_test_path("t/tests.py"))


# ---------------------------------------------------------------- profile probe
print("\n=== profile probe (画像) ===")
from teamfactory.profile_probe import profile_repo

good = profile_repo(mkrepo({
    "pyproject.toml": "[project]\nname='g'\ndependencies=['pytest']\n",
    "g/__init__.py": "def run(x):\n    return x\n",
    "tests/test_g.py": "from g import run\n\ndef test_run():\n    assert run(1) == 1\n",
}))
check("good repo -> good", good["suitability"] == "good")
check("good repo language python/pip", good["language"] == "python" and good["ecosystem"] == "pip")
check("good repo framework pytest", good["test_framework"] == "pytest")
check("good repo counts a test case", good["size"]["test_cases_est"] == 1)

notest = profile_repo(mkrepo({"pyproject.toml": "[project]\nname='n'\n", "n/__init__.py": "x=1\n"}))
check("no tests -> unsuitable", notest["suitability"] == "unsuitable")

tty = profile_repo(mkrepo({
    "pyproject.toml": "[project]\nname='t'\n",
    "t/__init__.py": "x=1\n",
    "tests/test_t.py": "import ptyprocess\n\ndef test_t():\n    assert True\n",
}))
check("pty in tests -> hard (the PyInquirer case, caught pre-agent)", tty["suitability"] == "hard")
check("hard reason mentions terminal", "terminal" in tty["suitability_reason"] or "pty" in tty["suitability_reason"].lower())
check("runtime_needs.tty is True", tty["runtime_needs"]["tty"] is True)

gpu = profile_repo(mkrepo({
    "pyproject.toml": "[project]\nname='p'\n",
    "p/model.py": "import torch\n\ndef f(x):\n    return x.cuda()\n",
    "tests/test_p.py": "import torch\n\ndef test_p():\n    assert torch.cuda.is_available()\n",
}))
check("cuda usage -> hard + gpu flag", gpu["suitability"] == "hard" and gpu["runtime_needs"]["gpu"] is True)

svc = profile_repo(mkrepo({
    "pyproject.toml": "[project]\nname='s'\n",
    "s/db.py": "x=1\n",
    "tests/test_s.py": "import redis\n\ndef test_s():\n    redis.Redis().ping()\n",
}))
check("redis in tests -> hard + external service", svc["suitability"] == "hard" and "redis" in svc["runtime_needs"]["external_services"])

syspkg = profile_repo(mkrepo({
    "pyproject.toml": "[project]\nname='y'\n",
    "y/__init__.py": "x=1\n",
    "tests/test_y.py": "def test_y():\n    assert True\n",
    ".github/workflows/ci.yml": "steps:\n  - run: sudo apt-get install -y libxml2-dev libxslt1-dev\n",
}))
check("CI apt-get -> hard + system_packages", syspkg["suitability"] == "hard" and "libxml2-dev" in syspkg["runtime_needs"]["system_packages"])

js = profile_repo(mkrepo({"package.json": "{}\n", "src/index.js": "x=1\n", "test/a.test.js": "it('x',()=>{})\n"}))
check("non-python -> hard (no adapter yet)", js["language"] == "javascript" and js["suitability"] == "hard")


# ---------------------------------------------------------------- conditional graph
print("\n=== ConditionalGraph routing ===")
from teamfactory.graph import Edge, Outcome, StageGraph, StageResult, StageSpec, build_graph
from teamfactory.profile import is_unsuitable

specs = {
    "profile": StageSpec(name="profile", runner=object(), success_edges=(
        Edge(to="", when=is_unsuitable, label="unsuitable_drop"),
        Edge(to="agent1", label="profiled"),
    )),
    "agent1": StageSpec(name="agent1", runner=object(), on_success=""),
}
g = StageGraph(entry="profile", stages=specs)
ok = StageResult.success()
check("good profile routes to agent1", g.next_stage(g["profile"], ok, 1, {"suitability": "good"}) == ("agent1", "profiled"))
check("hard profile routes to agent1", g.next_stage(g["profile"], ok, 1, {"suitability": "hard"}) == ("agent1", "profiled"))
check("unsuitable profile drops", g.next_stage(g["profile"], ok, 1, {"suitability": "unsuitable"}) == ("", "unsuitable_drop"))
check("missing profile defaults to proceed", g.next_stage(g["profile"], ok, 1, {}) == ("agent1", "profiled"))
# linear stages still behave exactly as before (backward compat)
check("linear on_success unchanged", g.next_stage(g["agent1"], ok, 1, {"suitability": "unsuitable"}) == ("", "success"))

# bad conditional edge target is rejected at construction
try:
    StageGraph(entry="p", stages={"p": StageSpec(name="p", runner=object(), success_edges=(Edge(to="nope"),))})
    check("conditional edge to missing stage rejected", False)
except ValueError:
    check("conditional edge to missing stage rejected", True)

# build_graph wiring: profile off by default, entry unchanged
g_off = build_graph(types.SimpleNamespace())
check("profile absent by default", "profile" not in g_off and g_off.entry == "agent1")
g_on = build_graph(types.SimpleNamespace(enable_profile=True))
check("profile is entry when enabled", g_on.entry == "profile" and "profile" in g_on)
check("profile -> agent1 default edge present", any(e.to == "agent1" for e in g_on["profile"].success_edges))
check("profile has an unsuitable drop edge", any(e.to == "" for e in g_on["profile"].success_edges))
# profile + dry_run compose
g_both = build_graph(types.SimpleNamespace(enable_profile=True, enable_dry_run=True))
check("profile+dry_run compose", g_both.entry == "profile" and "dry_run" in g_both and g_both["agent2_stage3"].on_success == "dry_run")


# ---------------------------------------------------------------- capabilities
print("\n=== CapabilityProbe parsing ===")
from teamfactory.capabilities import parse_capabilities

caps = parse_capabilities({"has_docker": True, "docker_info_ok": True, "nvidia_smi_ok": False,
                           "nvidia_dev": False, "registry_reachable": True, "pull_ok": False, "nproc": 16})
check("docker up but pull tested-false (the §05 egym case)", caps.has_docker and caps.can_pull_images is False)
check("max_parallel = cores-2", caps.max_parallel == 14 and caps.cpu_count == 16)
check("no gpu", caps.has_gpu is False)
caps2 = parse_capabilities({"has_docker": True, "docker_info_ok": False, "nproc": 1})
check("docker present but daemon down -> has_docker False", caps2.has_docker is False)
caps3 = parse_capabilities({"nvidia_dev": True, "registry_reachable": True, "nproc": 4})
check("gpu via /dev/nvidia0", caps3.has_gpu is True)
check("pull_ok absent -> falls back to network reachability", caps3.can_pull_images is True)


# ---------------------------------------------------------------- summary
print()
if FAILS:
    print(f"FAILED {len(FAILS)}: {FAILS}")
    raise SystemExit(1)
print("ALL GENERALIZATION TESTS PASSED")
