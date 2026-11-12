import pytest

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.workers.qa import validate_tool_batch, build_review_fallback, aggregate_usage
from eduflow.api.schemas import TokenUsage


def test_batch_rejects_unknown_second_tool():
    calls = [
        {
            "id": "call-1",
            "function": {
                "name": "search_course_notes",
                "arguments": {"keyword": "gravity"},
            },
        },
        {
            "id": "call-2",
            "function": {
                "name": "unknown_tool",
                "arguments": {},
            },
        },
    ]

    with pytest.raises(InvalidModelResponseError, match="invalid tool calls"):
        validate_tool_batch(calls)

def test_review_fallback_uses_retrieved_evidence():
    evidence = [
        "NOTE-01: Gravity attracts objects with mass.",
        "SCI101 meets Tuesday at 10:00 in Room B2.",
    ]

    result = build_review_fallback(evidence)

    assert result.key_points == evidence
    assert all(item in result.answer for item in evidence)
    assert result.needs_teacher_review is True


def test_review_fallback_with_no_evidence_says_not_found():
    result = build_review_fallback([])

    assert result.answer == "Not Found"
    assert result.key_points == ["Not Found"]
    assert result.needs_teacher_review is True

@pytest.mark.parametrize(
    ("turns", "expected"),
    [
        ([(10, 4), (20, 6)], (30, 10)),
        ([(10, 4), (20, None)], (30, None)),
        ([(None, 0), (20, 6)], (None, 6)),
        ([], (None, None)),
    ],
)
def test_aggregate_usage(turns, expected):
    usage = [
        TokenUsage(input_tokens=inputs, output_tokens=outputs)
        for inputs, outputs in turns
    ]

    total = aggregate_usage(usage)

    assert (total.input_tokens, total.output_tokens) == expected