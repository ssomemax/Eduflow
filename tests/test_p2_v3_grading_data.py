"""Guards for the audited p2_v3 grading cases.

The p2_v2 audit found rubrics that stacked "Deduct N" clauses on top of component points, evidence written as a
grader's narration, contradictory evidence, and generator monologue left in reference rationales. Each check below
fails with the rule the case author broke, so a new or edited case cannot reintroduce those defects.
"""

from fractions import Fraction
import json
from pathlib import Path
import re
import sys

from eduflow.approval.schemas import MessageTarget
from eduflow.workers.specialist_schemas import GradingRequest

ROOT = Path(__file__).resolve().parents[1]
EVALS_DIR = ROOT / "evals"
if str(EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(EVALS_DIR))

from _p2_common import DEFAULT_P2_V3_FREEZE, resolve_p2_suite, verify_p2_freeze  # noqa: E402
import p2_cloud_eval  # noqa: E402
import p2_grading_eval  # noqa: E402

CASE_FILE = ROOT / "data/synthetic/p2_v3/grading_cases.json"
DATA = json.loads(CASE_FILE.read_text(encoding="utf-8"))
CASES = DATA["cases"]

COMPONENT = re.compile(r"\(([a-z])\) (.+?) \[(\d+(?:\.\d+)?) pts\]")
HEADER = re.compile(r"^[^()]+ \((\d+(?:\.\d+)?) pts\)\. ")
STACKED_RULE = re.compile(r"\b(deduct\w*|penali[sz]\w*|award 0|minus)\b", re.IGNORECASE)
NARRATION = re.compile(
    r"\b(omit\w*|missing|fails? to|does not|did not|incorrect\w*|mistaken\w*|correctly|accurately|cleanly|"
    r"the student|student's work)\b",
    re.IGNORECASE,
)
MONOLOGUE = re.compile(r"\b(wait|let's|hmm|actually)\b|!", re.IGNORECASE)


def _criteria(case):
    return case["request"]["rubric"]["criteria"]


def test_p2_v3_freeze_is_intact_and_lf_only():
    assert b"\r\n" not in CASE_FILE.read_bytes(), "Save p2_v3 cases with LF line endings"
    info = verify_p2_freeze(["data/synthetic/p2_v3/grading_cases.json"], freeze_path=DEFAULT_P2_V3_FREEZE)
    assert info["manifest"] == "evals/p2_v3_freeze.json"
    assert resolve_p2_suite("p2_v3", "grading_cases.json") == ("data/synthetic/p2_v3/grading_cases.json", DEFAULT_P2_V3_FREEZE)


def test_p2_v3_has_no_routing_or_lesson_cases():
    for name in ("routing_cases.json", "lesson_cases.json"):
        try:
            resolve_p2_suite("p2_v3", name)
        except ValueError as error:
            assert "only provides grading_cases.json" in str(error)
        else:
            raise AssertionError(f"p2_v3 must not resolve {name}")


def test_every_case_validates_and_keeps_reference_fields_out_of_the_request():
    assert len(CASES) >= 20 and len({c["case_id"] for c in CASES}) == len(CASES)
    for case in CASES:
        req = GradingRequest.model_validate(case["request"])  # strict, extra="forbid"
        MessageTarget.model_validate(case["recipient"])
        ids = [criterion.criterion_id for criterion in req.rubric.criteria]
        assert set(case["reference_scores"]) == set(case["reference_breakdown"]) == set(ids), case["case_id"]
        assert not {"reference_breakdown", "reference_scores", "reference_rationale"} & set(case["request"])


def test_rubrics_are_additive_components_without_stacked_deductions():
    for case in CASES:
        for criterion in _criteria(case):
            where = f"{case['case_id']} {criterion['criterion_id']}"
            text = criterion["description"]
            assert not STACKED_RULE.search(text), (
                f"{where}: list only earned components; a 'Deduct N' clause lets the judge subtract a missing "
                "component twice")
            header = HEADER.match(text)
            assert header and Fraction(header.group(1)) == Fraction(str(criterion["maximum"])), (
                f"{where}: start with '<Title> (<maximum> pts). '")
            parsed = COMPONENT.findall(text)
            breakdown = case["reference_breakdown"][criterion["criterion_id"]]
            assert [(letter, label, Fraction(points)) for letter, label, points in parsed] == [
                (item["component"], item["anchor"], Fraction(str(item["points"]))) for item in breakdown
            ], f"{where}: rubric components and reference_breakdown must match one to one"
            assert sum(Fraction(str(item["points"])) for item in breakdown) == Fraction(str(criterion["maximum"])), (
                f"{where}: component points must sum to the criterion maximum")
            anchors = [item["anchor"] for item in breakdown]
            assert len(set(anchors)) == len(anchors), f"{where}: component anchors must be distinct"
            for anchor in anchors:
                # Same boundary rule the judge validator applies to rubric_anchor.
                assert re.search(rf"(?<!\w){re.escape(anchor)}(?!\w)", text), f"{where}: anchor not quotable"


def test_reference_scores_are_derived_from_the_breakdown():
    for case in CASES:
        catalog = set(case["request"]["submission_evidence"])
        total = Fraction(0)
        for criterion in _criteria(case):
            cid = criterion["criterion_id"]
            breakdown = case["reference_breakdown"][cid]
            earned = sum(Fraction(str(item["points"])) for item in breakdown if item["earned"])
            assert Fraction(str(case["reference_scores"][cid])) == earned, f"{case['case_id']} {cid}: score != earned"
            for item in breakdown:
                assert set(item["evidence_refs"]) <= catalog, f"{case['case_id']} {cid}: unknown evidence key"
                if item["earned"]:
                    assert item["evidence_refs"], f"{case['case_id']} {cid}: earned component needs evidence"
            total += earned
        maximum = sum(Fraction(str(criterion["maximum"])) for criterion in _criteria(case))
        assert Fraction(str(case["reference_total"])) == total
        assert Fraction(str(case["maximum_total"])) == maximum
        assert abs(case["reference_normalized"] - float(total / maximum * 100)) < 1e-4
        assert f"Total {float(total):g}/{float(maximum):g}." in case["reference_rationale"]


def test_evidence_is_student_work_and_text_has_no_generator_residue():
    for case in CASES:
        for key, line in case["request"]["submission_evidence"].items():
            assert re.fullmatch(r"line-\d+", key)
            assert not NARRATION.search(line), (
                f"{case['case_id']} {key}: write what the student wrote, not a grader's verdict")
            assert not MONOLOGUE.search(line), f"{case['case_id']} {key}: remove authoring residue"
        assert not MONOLOGUE.search(case["reference_rationale"]), f"{case['case_id']}: rationale has residue"
        for criterion in _criteria(case):
            assert not MONOLOGUE.search(criterion["description"]), f"{case['case_id']}: rubric has residue"


def test_score_distribution_is_varied():
    norms = [case["reference_normalized"] for case in CASES]
    assert sum(n == 100.0 for n in norms) >= 2 and min(norms) <= 25.0
    assert {case["quality_tier"] for case in CASES} == {"strong", "mid", "weak"}
    first_reduced = sum(case["reference_scores"]["C1"] < _criteria(case)[0]["maximum"] for case in CASES)
    assert first_reduced >= 0.4 * len(CASES), "At least 40% of cases must lose points on C1"
    assert {len(_criteria(case)) for case in CASES} >= {2, 3, 4}
    absent = sum(not item["evidence_refs"] for case in CASES
                 for items in case["reference_breakdown"].values() for item in items)
    assert absent >= 3, "Include work that is absent, not only work that is wrong"


def test_p2_v3_shares_nothing_with_earlier_suites():
    earlier = []
    for path in ("data/synthetic/p2/grading_cases.json", "data/synthetic/p2_v2/grading_cases.json"):
        earlier += json.loads((ROOT / path).read_text(encoding="utf-8"))["cases"]
    old_ids = {c["request"]["submission_id"] for c in earlier}
    old_lines = {line.strip().lower() for c in earlier for line in c["request"]["submission_evidence"].values()}
    for case in CASES:
        assert case["request"]["submission_id"] not in old_ids
        assert not {line.strip().lower() for line in case["request"]["submission_evidence"].values()} & old_lines


def test_cloud_eval_grades_p2_v3_and_pins_its_manifest():
    assert p2_cloud_eval.SUITES == {"routing": "p2_v2", "grading": "p2_v3", "lesson": "p2_v2"}
    ids = {case["case_id"] for case in CASES}
    assert set(p2_cloud_eval.SMOKE_CASES["grading"]) <= ids
    assert p2_cloud_eval.LIVE["grading"][1] == len(CASES)
    assert p2_cloud_eval.verify_freezes()["evals/p2_v3_freeze.json"] == 1
    assert p2_cloud_eval.live_case_ids(p2_grading_eval, "grading") == [case["case_id"] for case in CASES]


def test_p2_v3_mock_run_reproduces_every_reference(tmp_path):
    out = tmp_path / "grading.json"
    assert p2_grading_eval.main(["--suite", "p2_v3", "--mode", "mock", "--output", str(out)]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    metrics = report["metrics"]
    assert report["suite"] == "p2_v3" and report["freeze"]["manifest"] == "evals/p2_v3_freeze.json"
    assert metrics["valid_graded_assignments"] == len(CASES)
    assert metrics["mae_percentage_points"] == 0.0 and metrics["diagnostic_criterion_mae_pp"] == 0.0
    assert metrics["complete_criteria"] == metrics["expected_criteria"] == sum(len(_criteria(c)) for c in CASES)
    for row in report["cases"]:
        assert row["proposed_criterion_scores"] == row["reference_scores"]
