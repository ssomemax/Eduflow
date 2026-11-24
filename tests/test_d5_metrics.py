"""Metrics must keep invalid output separate from abstention."""
import runpy
from pathlib import Path


def test_invalid_http_output_does_not_count_as_abstention():
    summarize = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "evals/d5_repair.py")
    )["summarize"]
    base = dict(selected=[], selected_none=False, abstained=False,
                citations=[], citations_valid=True, calls=[], duration_ms=1)
    rows = [
        {**base, "gold": ["doc@1/p001"], "http": 502},
        {**base, "gold": [], "http": 502},
        {**base, "gold": [], "http": 200, "selected_none": True, "abstained": True},
    ]
    metrics = summarize(rows)
    assert metrics["post_selection_hits"] == 0
    assert metrics["selection_abstentions"] == 1
    assert metrics["api_abstentions"] == 1
    assert metrics["invalid_outputs"] == 2
