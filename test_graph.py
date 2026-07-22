"""Exercise the declarative stage graph with fake stages: no model, no docker."""
from __future__ import annotations

import shutil
import tempfile
import types
from pathlib import Path

from teamfactory.artifacts import ItemRef
from teamfactory.graph import Outcome, StageGraph, StageResult, StageSpec
from teamfactory.scheduler import StreamingPipeline

TMP = Path(tempfile.mkdtemp(prefix="tf_graph_"))
SEEN: list[tuple[str, str, int, str]] = []   # (stage, task, attempt, last_error)


class Flaky:
    """Fails the first `fail_times` runs of each item, then succeeds."""

    def __init__(self, name, fail_times=0, error="boom"):
        self.name, self.fail_times, self.error = name, fail_times, error
        self.runs: dict[str, int] = {}

    def run(self, args, ref: ItemRef) -> StageResult:
        SEEN.append((self.name, ref.task_id, ref.attempt, ref.last_error))
        self.runs[ref.task_id] = self.runs.get(ref.task_id, 0) + 1
        if self.runs[ref.task_id] <= self.fail_times:
            return StageResult.failed(f"{self.error} (run {self.runs[ref.task_id]})")
        return StageResult.success()


class Filter:
    name = "filter_stage"

    def run(self, args, ref: ItemRef) -> StageResult:
        SEEN.append((self.name, ref.task_id, ref.attempt, ref.last_error))
        return StageResult.filtered("too_small")


class Crasher:
    name = "crasher"

    def run(self, args, ref: ItemRef) -> StageResult:
        SEEN.append((self.name, ref.task_id, ref.attempt, ref.last_error))
        raise RuntimeError("stage exploded")


def make_args(jsonl: Path):
    return types.SimpleNamespace(
        repo_jsonl=str(jsonl), limit=0, start_index=0,
        work_dir=str(TMP / "work"), run_dir=str(TMP / "runs"),
        error_output=str(TMP / "err.jsonl"), output=str(TMP / "out.jsonl"),
        remote_work_root=str(TMP / "tasks"), ssh_pass_file="",
        tp=2, pp=2, agent1_concurrency=2, agent2_concurrency=2,
        stage_max_attempts=2,
    )


def run_graph(graph_builder, urls):
    SEEN.clear()
    jsonl = TMP / "repos.jsonl"
    jsonl.write_text("".join('{"url": "%s"}\n' % u for u in urls), encoding="utf-8")
    args = make_args(jsonl)
    pipe = StreamingPipeline(args, graph=graph_builder())
    pipe.run()
    return pipe.counts


def check(label, cond):
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    return cond


ok = True
print("=== 1. 失败一次后重试成功,且失败原因被转发给下一次尝试 ===")
counts = run_graph(
    lambda: StageGraph(
        entry="a",
        stages={"a": StageSpec(name="a", runner=Flaky("a", fail_times=1, error="net hiccup"), max_attempts=2)},
    ),
    ["https://github.com/x/one"],
)
attempts = [(s, at, err) for s, _t, at, err in SEEN]
print(f"  实际执行: {attempts}")
ok &= check("stage a 跑了 2 次(第 1 次失败,第 2 次重试)", len(attempts) == 2)
ok &= check("第 2 次 attempt=2", attempts[1][1] == 2)
ok &= check("第 2 次收到了上次的失败原因(错误转发)", "net hiccup" in attempts[1][2])
ok &= check("计数区分 failed / success", counts["a:failed"] == 1 and counts["a:success"] == 1)
ok &= check("记录了 1 次 retry", counts["a:retry"] == 1)

print("\n=== 2. 一直失败 -> 用尽重试后丢弃,不再无限循环 ===")
counts = run_graph(
    lambda: StageGraph(
        entry="a",
        stages={"a": StageSpec(name="a", runner=Flaky("a", fail_times=99), max_attempts=3)},
    ),
    ["https://github.com/x/two"],
)
print(f"  counts: {dict(counts)}")
ok &= check("恰好跑 3 次就停(max_attempts=3)", counts["a:launched"] == 3)
ok &= check("3 次全部计为 failed", counts["a:failed"] == 3)
ok &= check("最终被 dropped", counts["a:dropped"] == 1)
ok &= check("没有任何 success", counts.get("a:success", 0) == 0)

print("\n=== 3. 回边:失败后转发到另一个 stage(错误转发/triage) ===")
counts = run_graph(
    lambda: StageGraph(
        entry="a",
        stages={
            "a": StageSpec(name="a", runner=Flaky("a", fail_times=99), on_success="b",
                           on_failure="triage", max_attempts=1),
            "b": StageSpec(name="b", runner=Flaky("b")),
            "triage": StageSpec(name="triage", runner=Flaky("triage")),
        },
    ),
    ["https://github.com/x/three"],
)
stages_run = [s for s, _t, _a, _e in SEEN]
print(f"  实际路径: {stages_run}")
ok &= check("a 失败后走了回边到 triage", stages_run == ["a", "triage"])
ok &= check("a 计为 forwarded", counts["a:forwarded"] == 1)
ok &= check("成功路径 b 没被执行", "b" not in stages_run)

print("\n=== 4. FILTERED 是主动丢弃,不是失败,且不重试 ===")
counts = run_graph(
    lambda: StageGraph(
        entry="f",
        stages={"f": StageSpec(name="f", runner=Filter(), on_success="a", max_attempts=3),
                "a": StageSpec(name="a", runner=Flaky("a"))},
    ),
    ["https://github.com/x/four"],
)
print(f"  counts: {dict(counts)}")
ok &= check("只跑 1 次,filtered 不触发重试", counts["f:launched"] == 1)
ok &= check("计为 filtered 而非 failed", counts["f:filtered"] == 1 and counts.get("f:failed", 0) == 0)
ok &= check("下游 a 未执行", counts.get("a:launched", 0) == 0)

print("\n=== 5. 真 bug 回归:stage 抛异常必须计为 failed,不能计成 done ===")
counts = run_graph(
    lambda: StageGraph(entry="c", stages={"c": StageSpec(name="c", runner=Crasher(), max_attempts=1)}),
    ["https://github.com/x/five"],
)
print(f"  counts: {dict(counts)}")
ok &= check("抛异常计为 failed", counts["c:failed"] == 1)
ok &= check("没有假的 success", counts.get("c:success", 0) == 0)
ok &= check("旧的 'done' 计数已彻底消失", not any(k.endswith(":done") for k in counts))

print("\n=== 6. 图的自校验:指向不存在的 stage 必须报错 ===")
try:
    StageGraph(entry="a", stages={"a": StageSpec(name="a", runner=Flaky("a"), on_success="nope")})
    ok &= check("应当抛 ValueError", False)
except ValueError as exc:
    ok &= check(f"正确拒绝了坏边: {exc}", True)

shutil.rmtree(TMP, ignore_errors=True)
print("\n" + ("全部通过" if ok else "有失败项"))
raise SystemExit(0 if ok else 1)
