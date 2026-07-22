from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Protocol

from teamfactory.artifacts import ItemRef


class Outcome(str, Enum):
    """What a stage decided about an item.

    The old code expressed all three of these as ``return ""``, so the scheduler
    could not tell a finished item from a dropped one from a crashed one and
    counted every case as ``done``. They are different things: SUCCESS advances,
    FILTERED is a deliberate, final drop that is nobody's fault, and FAILED is
    the only one that may be retried or forwarded.
    """

    SUCCESS = "success"
    FILTERED = "filtered"
    FAILED = "failed"


@dataclass(frozen=True)
class StageResult:
    outcome: Outcome
    error: str = ""
    reason: str = ""

    @classmethod
    def success(cls) -> StageResult:
        return cls(Outcome.SUCCESS)

    @classmethod
    def filtered(cls, reason: str) -> StageResult:
        return cls(Outcome.FILTERED, reason=reason)

    @classmethod
    def failed(cls, error: str) -> StageResult:
        return cls(Outcome.FAILED, error=error)


class Stage(Protocol):
    name: str

    def run(self, args: Any, ref: ItemRef) -> StageResult: ...


@dataclass(frozen=True)
class Edge:
    """A conditional success edge, evaluated against an item's profile.

    ``when`` is a pure predicate on the profile dict (no side effects, so the graph
    stays testable and free). ``None`` means unconditional -- put it last as the
    default. ``to == ""`` is a deliberate route off the pipeline (e.g. reject an
    ``unsuitable`` repo). Edges are tried in order; first match wins.
    """

    to: str
    when: Callable[[dict], bool] | None = None
    label: str = "routed"


@dataclass(frozen=True)
class StageSpec:
    """One node of the pipeline graph.

    ``on_success`` / ``on_failure`` are the plain linear edges. ``on_failure`` may
    point backwards (to this stage or an earlier one), which is what makes error
    forwarding expressible; ``max_attempts`` is what keeps a back edge from looping
    forever.

    ``success_edges``, when non-empty, replaces ``on_success`` with profile-driven
    routing: the pipeline shape now depends on *what kind of repo this is* (§3.3).
    The routing is still deterministic and unit-testable -- predicates only read
    profile data, and no model decides the path.
    """

    name: str
    runner: Any
    on_success: str = ""
    on_failure: str = ""
    max_attempts: int = 1
    concurrency_attr: str = ""
    success_edges: tuple[Edge, ...] = ()

    def concurrency(self, args: Any) -> int:
        if not self.concurrency_attr:
            return 0
        return int(getattr(args, self.concurrency_attr, 0) or 0)


@dataclass
class StageGraph:
    entry: str
    stages: dict[str, StageSpec] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.entry not in self.stages:
            raise ValueError(f"entry stage {self.entry!r} is not in the graph")
        for spec in self.stages.values():
            for edge, target in (("on_success", spec.on_success), ("on_failure", spec.on_failure)):
                if target and target not in self.stages:
                    raise ValueError(f"stage {spec.name!r} has {edge}={target!r}, which is not a stage")
            for cond in spec.success_edges:
                if cond.to and cond.to not in self.stages:
                    raise ValueError(f"stage {spec.name!r} has a success edge to {cond.to!r}, which is not a stage")
            if spec.max_attempts < 1:
                raise ValueError(f"stage {spec.name!r} needs max_attempts >= 1")

    def __getitem__(self, name: str) -> StageSpec:
        return self.stages[name]

    def __contains__(self, name: str) -> bool:
        return name in self.stages

    def names(self) -> list[str]:
        return list(self.stages)

    def next_stage(
        self, spec: StageSpec, result: StageResult, attempts: int, profile: dict | None = None
    ) -> tuple[str, str]:
        """Route one finished item. Returns (next stage name, why).

        An empty next stage means the item leaves the pipeline here. When the stage
        has ``success_edges``, a SUCCESS is routed by the first edge whose predicate
        matches the item's ``profile`` (``why`` carries the edge label so the drop
        or branch is visible in the logs).
        """
        if result.outcome is Outcome.SUCCESS:
            if spec.success_edges:
                data = profile or {}
                for edge in spec.success_edges:
                    if edge.when is None or edge.when(data):
                        return edge.to, edge.label
                return "", "no_route"
            return spec.on_success, "success"
        if result.outcome is Outcome.FILTERED:
            return "", "filtered"
        if attempts < spec.max_attempts:
            return spec.name, "retry"
        if spec.on_failure:
            return spec.on_failure, "forwarded"
        return "", "exhausted"


def build_graph(args: Any) -> StageGraph:
    """The TeamFactory pipeline, declared rather than hardcoded in return values.

    Retry budgets differ per stage because the failures differ in kind, and a retry
    is only worth its cost when a second attempt can actually change the outcome:

    * agent1 fails when a repository is genuinely hostile to a headless container --
      a test suite that needs a TTY, a dependency that no longer builds. Rerunning
      the same agent against the same repository reproduces the same wall, at 30+
      minutes a go, so it defaults to a single attempt.
    * agent2_stage3 fails mostly on its own output (a start.md missing a required
      section). The error names exactly what is wrong, it is fed back into the retry
      prompt, and the next attempt usually fixes it -- so retries pay for themselves.
    """
    from teamfactory.stages.agent1 import Agent1Stage
    from teamfactory.stages.agent2_stage3 import Agent2Stage3
    from teamfactory.stages.stage2_ast import Stage2AstStage

    override = getattr(args, "stage_max_attempts", None)

    def attempts(attr: str, default: int) -> int:
        if override:
            return max(1, int(override))
        return max(1, int(getattr(args, attr, default) or default))

    # dry_run is opt-in: it proves the just-materialized instance scores
    # reward>=1.0 when the oracle answer is dropped in. Off by default so existing
    # full runs are unchanged; when on, it becomes agent2_stage3's success edge and
    # a failing dry_run marks the instance as not self-verifying. See dry_run.py.
    enable_dry_run = bool(getattr(args, "enable_dry_run", False))
    stage3_success = "dry_run" if enable_dry_run else ""

    specs = [
        StageSpec(
            name="agent1",
            runner=Agent1Stage(),
            on_success="stage2_ast",
            max_attempts=attempts("agent1_max_attempts", 1),
            concurrency_attr="agent1_concurrency",
        ),
        StageSpec(
            name="stage2_ast",
            runner=Stage2AstStage(),
            on_success="agent2_stage3",
            max_attempts=attempts("stage2_max_attempts", 2),
        ),
        StageSpec(
            name="agent2_stage3",
            runner=Agent2Stage3(),
            on_success=stage3_success,
            max_attempts=attempts("agent2_max_attempts", 3),
            concurrency_attr="agent2_concurrency",
        ),
    ]
    if enable_dry_run:
        from teamfactory.dry_run import DryRunStage

        specs.append(
            StageSpec(
                name="dry_run",
                runner=DryRunStage(),
                on_success="",
                max_attempts=attempts("dry_run_max_attempts", 1),
            )
        )

    # profile is opt-in and, when on, becomes the entry: it looks at the repo
    # *before* agent1 clones and env-solves, and routes on suitability. An
    # ``unsuitable`` repo (no tests, or tests that need a human) is rejected here
    # instead of after agent1 burns 30+ minutes hitting the wall (§2.3). ``good``
    # and ``hard`` both proceed to agent1; ``hard`` is flagged so downstream can
    # adjust. See profile.py.
    entry = "agent1"
    enable_profile = bool(getattr(args, "enable_profile", False))
    if enable_profile:
        from teamfactory.profile import ProfileStage, is_unsuitable

        specs.insert(
            0,
            StageSpec(
                name="profile",
                runner=ProfileStage(),
                success_edges=(
                    Edge(to="", when=is_unsuitable, label="unsuitable_drop"),
                    Edge(to="agent1", label="profiled"),
                ),
                max_attempts=attempts("profile_max_attempts", 1),
            ),
        )
        entry = "profile"

    return StageGraph(entry=entry, stages={spec.name: spec for spec in specs})
