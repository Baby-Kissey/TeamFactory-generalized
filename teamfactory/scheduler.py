from __future__ import annotations

import os
import signal
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import replace
from pathlib import Path
from typing import Any

from teamfactory.artifacts import ItemRef, append_jsonl, ensure_dir, read_stage, write_json
from teamfactory.graph import Outcome, StageGraph, StageResult, build_graph
from teamfactory.remote import prepare_sshpass
from teamfactory.repo_source import read_repo_jsonl, task_id_for_url


# A failed item that keeps getting forwarded must still terminate. This bounds the
# total moves one item can make, independent of any single stage's max_attempts.
MAX_HOPS_PER_ITEM = 24


class StreamingPipeline:
    def __init__(self, args: Any, graph: StageGraph | None = None) -> None:
        self.args = args
        self.graph = graph or build_graph(args)
        self.run_id = time.strftime("%Y%m%d_%H%M%S")
        args.run_dir = str(Path(args.run_dir) / self.run_id)
        ensure_dir(args.run_dir)
        ensure_dir(Path(args.work_dir) / "items")
        self.tp = max(1, int(args.tp))
        self.pp = max(1, int(args.pp))
        self.ingress: deque[ItemRef] = deque()
        self.queues: list[dict[str, deque[ItemRef]]] = [
            {stage: deque() for stage in self.graph.names()} for _ in range(self.tp)
        ]
        self.active: dict[Future[StageResult], tuple[int, str, ItemRef]] = {}
        self.counts: Counter[str] = Counter()
        self.attempts: Counter[tuple[str, str]] = Counter()
        self.hops: Counter[str] = Counter()
        self.stop_requested = False

    def lane_capacity(self) -> int:
        return self.pp + 1

    def load_items(self) -> list[ItemRef]:
        records = read_repo_jsonl(self.args.repo_jsonl)
        if self.args.start_index:
            records = records[self.args.start_index :]
        if self.args.limit > 0:
            records = records[: self.args.limit]
        items: list[ItemRef] = []
        for offset, record in enumerate(records):
            url = str(record["url"])
            items.append(
                ItemRef(
                    index=self.args.start_index + offset,
                    url=url,
                    task_id=task_id_for_url(url),
                    lane=-1,
                )
            )
        return items

    def event(self, row: dict[str, Any]) -> None:
        append_jsonl(Path(self.args.run_dir) / "pipeline_events.jsonl", {**row, "timestamp": int(time.time())})

    def run(self) -> int:
        self.install_signal_handlers()
        prepare_sshpass(self.args.ssh_pass_file)
        items = self.load_items()
        for item in items:
            self.ingress.append(item)
        entry = self.graph.entry
        self.event(
            {
                "event": "pipeline_start",
                "queue_size": len(items),
                "tp": self.tp,
                "pp": self.pp,
                "entry_stage": entry,
                "graph": {
                    spec.name: {
                        "on_success": spec.on_success or None,
                        "on_failure": spec.on_failure or None,
                        "max_attempts": spec.max_attempts,
                    }
                    for spec in self.graph.stages.values()
                },
                "remote_host": getattr(self.args, "remote_host", ""),
                "remote_work_root": self.args.remote_work_root,
            }
        )
        print(
            f"queue_size={len(items)} tp={self.tp} pp={self.pp} "
            f"entry={entry} run_dir={self.args.run_dir}",
            flush=True,
        )
        max_workers = max(1, self.tp * self.lane_capacity())
        exit_code = 0
        try:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                while (self.any_queued() or self.active) and not self.stop_requested:
                    self.launch_ready(pool)
                    self.write_checkpoint(complete=False)
                    if not self.active:
                        time.sleep(0.2)
                        continue
                    done, _ = wait(set(self.active), timeout=1, return_when=FIRST_COMPLETED)
                    for future in done:
                        lane, stage, ref = self.active.pop(future)
                        self.settle(future, lane, stage, ref)
        except BaseException as exc:
            exit_code = 130 if isinstance(exc, KeyboardInterrupt) else 1
            self.write_checkpoint(complete=False, error=repr(exc))
            if not isinstance(exc, KeyboardInterrupt):
                raise
        if self.stop_requested:
            exit_code = 130
        complete = exit_code == 0 and not self.any_queued() and not self.active
        self.write_checkpoint(complete=complete)
        print(f"complete counts={dict(self.counts)}", flush=True)
        return exit_code

    def settle(self, future: Future[StageResult], lane: int, stage: str, ref: ItemRef) -> None:
        """Record what a finished stage decided, then route the item by the graph."""
        spec = self.graph[stage]
        try:
            result = future.result()
            if not isinstance(result, StageResult):
                raise TypeError(f"stage {stage!r} returned {type(result).__name__}, expected StageResult")
        except Exception as exc:
            # A stage that raised is a failure, not a completion. The old scheduler
            # counted it as done.
            result = StageResult.failed(repr(exc))

        attempts = self.attempts[(ref.task_id, stage)]
        self.counts[f"{stage}:{result.outcome.value}"] += 1
        self.counts[f"lane{lane}:{stage}:{result.outcome.value}"] += 1

        # Conditional success edges (e.g. profile suitability) route on the item's
        # profile; a plain linear stage ignores it, so only pay the read then.
        profile_data: dict = {}
        if spec.success_edges:
            profile_data = (read_stage(self.args, ref.task_id, "profile", {}) or {}).get("profile") or {}
        next_stage, why = self.graph.next_stage(spec, result, attempts, profile_data)
        self.hops[ref.task_id] += 1
        if next_stage and self.hops[ref.task_id] >= MAX_HOPS_PER_ITEM:
            next_stage, why = "", "hop_limit"
        # A SUCCESS that a conditional edge routes off the pipeline (unsuitable repo)
        # is a deliberate drop, not a silent completion -- surface it like a filter.
        routed_drop = result.outcome is Outcome.SUCCESS and not next_stage and bool(spec.success_edges)
        if routed_drop:
            self.event(
                {
                    "event": "stage_routed_drop",
                    "lane": lane,
                    "stage": stage,
                    "task_id": ref.task_id,
                    "url": ref.url,
                    "routing": why,
                    "profile_suitability": profile_data.get("suitability"),
                    "profile_reason": profile_data.get("suitability_reason"),
                }
            )
            self.counts[f"{stage}:dropped"] += 1

        detail = result.error or result.reason
        print(
            f"[{ref.index}] lane={lane} {stage} {result.outcome.value}"
            f"{f' ({why})' if why not in {'success', 'filtered'} else ''}"
            f" task_id={ref.task_id}"
            f"{f' -> {next_stage}' if next_stage else ''}"
            f"{f' :: {detail[:160]}' if detail else ''}",
            flush=True,
        )
        if result.outcome is not Outcome.SUCCESS:
            self.event(
                {
                    "event": f"stage_{result.outcome.value}",
                    "lane": lane,
                    "stage": stage,
                    "task_id": ref.task_id,
                    "url": ref.url,
                    "attempt": attempts,
                    "max_attempts": spec.max_attempts,
                    "routing": why,
                    "next_stage": next_stage or None,
                    "error": result.error,
                    "reason": result.reason,
                }
            )
        if why in {"exhausted", "hop_limit"}:
            self.counts[f"{stage}:dropped"] += 1

        if not next_stage:
            return
        if why == "retry":
            self.counts[f"{stage}:retry"] += 1
        elif why == "forwarded":
            self.counts[f"{stage}:forwarded"] += 1
        # Carry the failure text forward so the next run of the stage can act on it.
        forwarded = replace(
            ref,
            attempt=self.attempts[(ref.task_id, next_stage)] + 1,
            last_error=result.error if result.outcome is Outcome.FAILED else "",
        )
        self.queues[lane][next_stage].append(forwarded)

    def any_queued(self) -> bool:
        return bool(self.ingress) or any(queue for lane in self.queues for queue in lane.values())

    def lane_load(self, lane: int) -> int:
        queued = sum(len(queue) for queue in self.queues[lane].values())
        active = sum(1 for active_lane, _stage, _ref in self.active.values() if active_lane == lane)
        return queued + active

    def assign_ingress_to_lanes(self, active_by_lane_stage: Counter[tuple[int, str]]) -> None:
        entry = self.graph.entry
        while self.ingress:
            candidates: list[tuple[int, int]] = []
            for lane in range(self.tp):
                if self.lane_load(lane) >= self.lane_capacity():
                    continue
                if len(self.queues[lane][entry]) + active_by_lane_stage[(lane, entry)] > 0:
                    continue
                candidates.append((self.lane_load(lane), lane))
            if not candidates:
                return
            load, lane = min(candidates)
            ref = replace(self.ingress.popleft(), lane=lane)
            self.queues[lane][entry].append(ref)
            self.counts["assigned"] += 1
            self.counts[f"lane{lane}:assigned"] += 1
            self.event(
                {
                    "event": "assigned",
                    "lane": lane,
                    "lane_load_before": load,
                    "index": ref.index,
                    "task_id": ref.task_id,
                    "url": ref.url,
                }
            )

    def launch_ready(self, pool: ThreadPoolExecutor) -> None:
        active_by_lane_stage = Counter((lane, stage) for lane, stage, _ref in self.active.values())
        active_by_stage = Counter(stage for _lane, stage, _ref in self.active.values())
        self.assign_ingress_to_lanes(active_by_lane_stage)
        for lane, lane_queues in enumerate(self.queues):
            active_in_lane = sum(1 for active_lane, _stage, _ref in self.active.values() if active_lane == lane)
            if active_in_lane >= self.lane_capacity():
                continue
            for stage, queue in lane_queues.items():
                if not queue:
                    continue
                if active_by_lane_stage[(lane, stage)] > 0:
                    continue
                limit = self.graph[stage].concurrency(self.args)
                if limit > 0 and active_by_stage[stage] >= limit:
                    continue
                ref = queue.popleft()
                self.attempts[(ref.task_id, stage)] += 1
                attempt = self.attempts[(ref.task_id, stage)]
                future = pool.submit(self.graph[stage].runner.run, self.args, ref)
                self.active[future] = (lane, stage, ref)
                active_by_lane_stage[(lane, stage)] += 1
                active_by_stage[stage] += 1
                self.counts[f"{stage}:launched"] += 1
                self.counts[f"lane{lane}:{stage}:launched"] += 1
                suffix = f" attempt={attempt}/{self.graph[stage].max_attempts}" if attempt > 1 else ""
                print(f"[{ref.index}] lane={lane} {stage} launched task_id={ref.task_id}{suffix}", flush=True)

    def queue_snapshot(self) -> dict[str, Any]:
        return {
            "ingress": len(self.ingress),
            "lanes": [{stage: len(queue) for stage, queue in lane.items() if queue} for lane in self.queues],
        }

    def active_snapshot(self) -> list[dict[str, Any]]:
        return [
            {"lane": lane, "stage": stage, "task_id": ref.task_id, "index": ref.index, "attempt": ref.attempt}
            for lane, stage, ref in self.active.values()
        ]

    def write_checkpoint(self, *, complete: bool, error: str = "") -> None:
        write_json(
            Path(self.args.run_dir) / "checkpoint.json",
            {
                "complete": complete,
                "pid": os.getpid(),
                "tp": self.tp,
                "pp": self.pp,
                "lane_capacity": self.lane_capacity(),
                "counts": dict(self.counts),
                "active": self.active_snapshot(),
                "queued": self.queue_snapshot(),
                "error": error,
                "updated_at": int(time.time()),
            },
        )

    def install_signal_handlers(self) -> None:
        def mark_stop(signum: int, _frame: Any) -> None:
            self.stop_requested = True
            self.event(
                {
                    "event": "signal_received",
                    "signal": signum,
                    "active": self.active_snapshot(),
                    "queued": self.queue_snapshot(),
                }
            )

        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(signum, mark_stop)
            except ValueError:
                pass
