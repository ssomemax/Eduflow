"""Frozen P1 relative concurrency benchmark (docs/evaluation.md Benchmark Protocol)."""
import asyncio
from pathlib import Path
import statistics
from time import perf_counter

import pytest

from eduflow.api import model_client
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.orchestration.scheduler import open_orchestrator
from eduflow.orchestration.scheduler_schemas import SchedulerConfig, TaskSpec
from eduflow.workers import qa, specialist_runtime

JOB_DURATION_SECONDS = 0.2
JOB_COUNT = 6
MEASURED_PAIRS = 5


async def _run_benchmark_pass(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, *, max_active: int, run_label: str,
) -> dict:
    async def simulated_io_job(query: str, **kwargs):
        await asyncio.sleep(JOB_DURATION_SECONDS)
        return (
            TeachingAnswer(answer=f"Simulated result for {query}", key_points=["P1"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", simulated_io_job)
    config = SchedulerConfig(
        max_active=max_active,
        max_queued=32,
        default_worker_timeout_seconds=60.0,
        default_model_timeout_seconds=30.0,
        shutdown_grace_seconds=15.0,
    )
    async with open_orchestrator(db_path, config=config) as orch:
        task_ids = [f"{run_label}-job-{i}" for i in range(JOB_COUNT)]
        t0 = perf_counter()
        job_starts: dict[str, float] = {}
        job_latencies: dict[str, float] = {}

        async def submit_and_measure(idx: int, tid: str) -> None:
            job_starts[tid] = perf_counter()
            await orch.submit(
                TaskSpec(
                    task_id=tid,
                    correlation_id=f"corr-{tid}",
                    origin_type="REQUEST",
                    origin_id=f"orig-{tid}",
                    worker_type="RAG_QA",
                    input=f"bench-query-{idx}",
                )
            )
            await orch.wait_for_task(tid)
            job_latencies[tid] = perf_counter() - job_starts[tid]

        await asyncio.gather(*(submit_and_measure(idx, tid) for idx, tid in enumerate(task_ids)))
        assert orch.active_count == 0
        elapsed = perf_counter() - t0
        records = await orch.collect(task_ids)

        latencies = [job_latencies[tid] for tid in task_ids]
        statuses = [rec.status for rec in records.values()]
        return {
            "run_label": run_label,
            "max_active": max_active,
            "elapsed_s": elapsed,
            "peak_active": orch.peak_active,
            "succeeded": sum(1 for s in statuses if s == "SUCCEEDED"),
            "failed": sum(1 for s in statuses if s == "FAILED"),
            "timed_out": sum(1 for s in statuses if s == "TIMED_OUT"),
            "min_latency_s": min(latencies),
            "max_latency_s": max(latencies),
        }


@pytest.mark.asyncio
async def test_frozen_p1_concurrency_benchmark(tmp_path: Path, monkeypatch):
    async def no_model(*args, **kwargs):
        pytest.fail("Benchmark must not invoke external model turns")

    monkeypatch.setattr(model_client, "request_model_turn", no_model)
    monkeypatch.setattr(specialist_runtime, "request_model_turn", no_model)
    monkeypatch.setattr(qa, "request_model_turn", no_model)

    # 1 unmeasured warmup run per mode.
    await _run_benchmark_pass(tmp_path / "warmup-seq.sqlite", monkeypatch, max_active=1, run_label="warmup-seq")
    await _run_benchmark_pass(tmp_path / "warmup-conc.sqlite", monkeypatch, max_active=3, run_label="warmup-conc")

    seq_runs: list[dict] = []
    conc_runs: list[dict] = []

    # 5 paired runs per mode, alternating mode order across pairs.
    for pair_idx in range(MEASURED_PAIRS):
        if pair_idx % 2 == 0:
            order = (("seq", 1), ("conc", 3))
        else:
            order = (("conc", 3), ("seq", 1))
        for mode, limit in order:
            db = tmp_path / f"pair-{pair_idx}-{mode}.sqlite"
            res = await _run_benchmark_pass(db, monkeypatch, max_active=limit, run_label=f"pair{pair_idx}-{mode}")
            if mode == "seq":
                seq_runs.append(res)
            else:
                conc_runs.append(res)

    for r in seq_runs:
        assert r["peak_active"] == 1
        assert r["succeeded"] == JOB_COUNT and r["failed"] == 0 and r["timed_out"] == 0
    for r in conc_runs:
        assert 2 <= r["peak_active"] <= 3
        assert r["succeeded"] == JOB_COUNT and r["failed"] == 0 and r["timed_out"] == 0

    seq_median = statistics.median(r["elapsed_s"] for r in seq_runs)
    conc_median = statistics.median(r["elapsed_s"] for r in conc_runs)
    speedup = seq_median / conc_median

    print("\n=== D10 P1 CONCURRENCY BENCHMARK (6 x 200ms async jobs, 5 paired runs) ===")
    for idx, (sr, cr) in enumerate(zip(seq_runs, conc_runs, strict=True), start=1):
        print(
            f"Pair {idx}: seq={sr['elapsed_s']:.4f}s (peak={sr['peak_active']}, ok={sr['succeeded']}/6) | "
            f"conc={cr['elapsed_s']:.4f}s (peak={cr['peak_active']}, ok={cr['succeeded']}/6)"
        )
    print(f"Sequential median: {seq_median:.4f}s | Concurrent median: {conc_median:.4f}s | Speedup: {speedup:.3f}x")

    assert speedup >= 1.8
