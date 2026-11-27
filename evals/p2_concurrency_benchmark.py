"""Frozen P1 relative concurrency benchmark runner (docs/evaluation.md Benchmark Protocol)."""

import argparse
import asyncio
import json
from pathlib import Path
import statistics
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from eduflow.api import model_client
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.orchestration.scheduler import open_orchestrator
from eduflow.orchestration.scheduler_schemas import SchedulerConfig, TaskSpec
from eduflow.workers import qa, specialist_runtime

from _p2_common import default_output_path, runtime_metadata, verify_p2_freeze, write_report

JOB_DURATION_SECONDS = 0.2
JOB_COUNT = 6
MEASURED_PAIRS = 5


async def _run_pass(db_path: Path, *, max_active: int, run_label: str) -> dict:
    async def simulated_io_job(query: str, **kwargs):
        await asyncio.sleep(JOB_DURATION_SECONDS)
        return (
            TeachingAnswer(answer=f"Benchmark {query}", key_points=["P1"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    config = SchedulerConfig(
        max_active=max_active,
        max_queued=32,
        default_worker_timeout_seconds=60.0,
        default_model_timeout_seconds=30.0,
        shutdown_grace_seconds=15.0,
    )
    with patch.object(qa, "run_qa", simulated_io_job):
        async with open_orchestrator(db_path, config=config) as orch:
            task_ids = [f"{run_label}-job-{i}" for i in range(JOB_COUNT)]
            latencies: dict[str, float] = {}
            t0 = perf_counter()

            async def submit_one(idx: int, tid: str) -> None:
                started = perf_counter()
                await orch.submit(
                    TaskSpec(
                        task_id=tid,
                        correlation_id=f"corr-{tid}",
                        origin_type="REQUEST",
                        origin_id=f"orig-{tid}",
                        worker_type="RAG_QA",
                        input=f"bench-{idx}",
                    )
                )
                await orch.wait_for_task(tid)
                latencies[tid] = round(perf_counter() - started, 6)

            await asyncio.gather(*(submit_one(idx, tid) for idx, tid in enumerate(task_ids)))
            assert orch.active_count == 0
            elapsed = round(perf_counter() - t0, 6)
            records = await orch.collect(task_ids)
            statuses = [rec.status for rec in records.values()]
            return {
                "run_label": run_label,
                "max_active": max_active,
                "elapsed_s": elapsed,
                "peak_active": orch.peak_active,
                "succeeded": sum(1 for s in statuses if s == "SUCCEEDED"),
                "failed": sum(1 for s in statuses if s == "FAILED"),
                "timed_out": sum(1 for s in statuses if s == "TIMED_OUT"),
                "per_job_latencies_s": [latencies[tid] for tid in task_ids],
            }


async def run_benchmark() -> dict:
    freeze_info = verify_p2_freeze()

    async def forbid_model(*args, **kwargs):
        raise AssertionError("Benchmark must not invoke external model turns")

    with (
        patch.object(model_client, "request_model_turn", forbid_model),
        patch.object(specialist_runtime, "request_model_turn", forbid_model),
        patch.object(qa, "request_model_turn", forbid_model),
        TemporaryDirectory() as tmpdir,
    ):
        tmp = Path(tmpdir)
        warmup_seq = await _run_pass(tmp / "warmup-seq.sqlite", max_active=1, run_label="warmup-seq")
        warmup_conc = await _run_pass(tmp / "warmup-conc.sqlite", max_active=3, run_label="warmup-conc")

        seq_runs: list[dict] = []
        conc_runs: list[dict] = []
        for pair_idx in range(MEASURED_PAIRS):
            order = (("seq", 1), ("conc", 3)) if pair_idx % 2 == 0 else (("conc", 3), ("seq", 1))
            for mode, limit in order:
                res = await _run_pass(
                    tmp / f"pair-{pair_idx}-{mode}.sqlite",
                    max_active=limit,
                    run_label=f"pair{pair_idx}-{mode}",
                )
                (seq_runs if mode == "seq" else conc_runs).append(res)

    seq_median = statistics.median(r["elapsed_s"] for r in seq_runs)
    conc_median = statistics.median(r["elapsed_s"] for r in conc_runs)
    speedup = seq_median / conc_median

    all_ok = (
        all(r["peak_active"] == 1 and r["succeeded"] == JOB_COUNT and r["failed"] == 0 and r["timed_out"] == 0 for r in seq_runs)
        and all(2 <= r["peak_active"] <= 3 and r["succeeded"] == JOB_COUNT and r["failed"] == 0 and r["timed_out"] == 0 for r in conc_runs)
    )
    passed = all_ok and speedup >= 1.8

    return {
        "gate": "Concurrency",
        "track": "DETERMINISTIC",
        "mode": "deterministic",
        "status": "PASS" if passed else "FAIL",
        "protocol": {
            "jobs_per_run": JOB_COUNT,
            "simulated_io_seconds": JOB_DURATION_SECONDS,
            "measured_pairs": MEASURED_PAIRS,
            "scheduler_config": {
                "sequential_max_active": 1,
                "concurrent_max_active": 3,
                "max_queued": 32,
                "worker_timeout_seconds": 60.0,
                "model_timeout_seconds": 30.0,
                "shutdown_grace_seconds": 15.0,
            },
        },
        "runtime": runtime_metadata(),
        "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
        "warmup": {"sequential": warmup_seq, "concurrent": warmup_conc},
        "measured": {"sequential": seq_runs, "concurrent": conc_runs},
        "metrics": {
            "sequential_median_s": round(seq_median, 6),
            "concurrent_median_s": round(conc_median, 6),
            "median_speedup": round(speedup, 4),
            "threshold_speedup": 1.8,
            "sequential_peak_max": max(r["peak_active"] for r in seq_runs),
            "concurrent_peak_max": max(r["peak_active"] for r in conc_runs),
            "total_failed": sum(r["failed"] for r in seq_runs + conc_runs),
            "total_timed_out": sum(r["timed_out"] for r in seq_runs + conc_runs),
        },
    }


def _to_markdown(report: dict) -> str:
    m = report["metrics"]
    lines = [
        "# P2 Concurrency Benchmark Report",
        "",
        f"- **Status:** {report['status']}",
        f"- **Git Commit:** `{report['runtime']['git_commit']}`",
        f"- **Sequential Median (`limit=1`):** {m['sequential_median_s']:.4f}s (peak={m['sequential_peak_max']})",
        f"- **Concurrent Median (`limit=3`):** {m['concurrent_median_s']:.4f}s (peak={m['concurrent_peak_max']})",
        f"- **Median Speedup:** {m['median_speedup']:.3f}x (threshold >= {m['threshold_speedup']}x)",
        f"- **Failed / Timed-Out:** {m['total_failed']} / {m['total_timed_out']}",
        "",
        "| Pair | Seq Elapsed (s) | Seq Peak | Conc Elapsed (s) | Conc Peak |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for idx, (sr, cr) in enumerate(zip(report["measured"]["sequential"], report["measured"]["concurrent"], strict=True), start=1):
        lines.append(f"| {idx} | {sr['elapsed_s']:.4f} | {sr['peak_active']} | {cr['elapsed_s']:.4f} | {cr['peak_active']} |")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=default_output_path("concurrency"))
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)
    report = asyncio.run(run_benchmark())
    write_report(report, args.output, markdown_path=args.markdown, markdown_text=_to_markdown(report))
    print(json.dumps({"status": report["status"], **report["metrics"]}))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
