"""Verify scoped evidence against an application-owned synthetic authority."""
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Protocol

from pydantic import JsonValue, ValidationError

from .specialist_schemas import (
    AssessmentRecordRef, AttainmentCountResult, AttainmentQuery, CanonicalAssessment,
    EvidenceDecision, EvidenceIssue, LessonRequest, RiskPreparationContext, StrictRecord,
    Text, _VerifiedAssessment,
)


class EvidenceAuthorityError(RuntimeError):
    """Authority initialization/runtime failure; never evidence abstention."""


class EvidenceAuthority(Protocol):
    def resolve_attainment(
        self, *, course_id: str, assessment_id: str, criterion_id: str, cohort_id: str,
    ) -> CanonicalAssessment | None:
        """Resolve current canonical scope; exclude caller-supplied versions from lookup."""
        ...

    def resolve_risk(self, *, case_id: str) -> RiskPreparationContext | None:
        """Resolve an application-owned pinned risk decision, without detecting risk."""
        ...


class _ManifestProvenance(StrictRecord):
    author: Text
    origin: Text
    factual_status: Text


class _RiskEntry(StrictRecord):
    context: RiskPreparationContext
    source_contract: Text
    # Archival source rows document the pinned decision. Only context is exposed.
    source_records: dict[Text, list[dict[Text, JsonValue]]]


class _AuthorityManifest(StrictRecord):
    schema_version: Literal["d8.1-authority-v1"]
    provenance: _ManifestProvenance
    assessments: list[CanonicalAssessment]
    risk_cases: list[_RiskEntry]


class ManifestEvidenceAuthority:
    def __init__(self, manifest_path: str | Path):
        try:
            manifest = _AuthorityManifest.model_validate_json(Path(manifest_path).read_bytes())
        except (OSError, ValidationError):
            raise EvidenceAuthorityError("Cannot load the configured evidence authority") from None
        self._assessments = {item.scope.scope_key(): item for item in manifest.assessments}
        self._risk_cases = {item.context.case_id: item.context for item in manifest.risk_cases}
        if len(self._assessments) != len(manifest.assessments) or len(self._risk_cases) != len(manifest.risk_cases):
            raise EvidenceAuthorityError("Evidence authority contains duplicate lookup keys")

    def resolve_attainment(
        self, *, course_id: str, assessment_id: str, criterion_id: str, cohort_id: str,
    ) -> CanonicalAssessment | None:
        item = self._assessments.get((course_id, assessment_id, criterion_id, cohort_id))
        return item.model_copy(deep=True) if item is not None else None

    def resolve_risk(self, *, case_id: str) -> RiskPreparationContext | None:
        item = self._risk_cases.get(case_id)
        return item.model_copy(deep=True) if item is not None else None


def parse_lesson_intake(payload: object) -> LessonRequest | None:
    """Return None for ambiguous operation; reject malformed explicitly typed input."""
    if isinstance(payload, Mapping) and "operation" not in payload:
        return None
    return LessonRequest.model_validate(payload)


def _reject(code, refs=()) -> EvidenceDecision:
    return EvidenceDecision(issues=[EvidenceIssue(code=code, refs=list(refs))])


def _record_issue(snapshot, canonical: CanonicalAssessment) -> EvidenceDecision | None:
    expected = {r.student_id: r for r in canonical.snapshot.records}
    members = set(canonical.expected_student_ids)
    supplied = set()
    for record in snapshot.records:
        if record.scope_key() != canonical.scope.scope_key():
            return _reject("SCOPE_MISMATCH")
        if record.criterion_version != canonical.scope.criterion_version:
            return _reject("CRITERION_VERSION_MISMATCH")
        if record.student_id not in members:
            return _reject("COHORT_MISMATCH")
        supplied.add(record.student_id)
        trusted = expected.get(record.student_id)
        if trusted is None:
            return _reject("MISSING_AUTHORITY_RECORD", [record.student_id])
        if record.record_id != trusted.record_id:
            return _reject("RECORD_CONTENT_MISMATCH", [trusted.record_id])
        if record.record_revision != trusted.record_revision:
            return _reject("STALE_RECORD", [trusted.record_id])
        if record != trusted:
            return _reject("RECORD_CONTENT_MISMATCH", [trusted.record_id])

    missing = members - supplied
    if missing:
        return _reject("MISSING_RECORD", sorted(missing))
    unassessed = [r.record_id for r in expected.values() if r.outcome == "UNASSESSED"]
    if unassessed:
        return _reject("UNASSESSED_RECORD", unassessed)
    return None


def check_evidence(request: LessonRequest, authority: EvidenceAuthority) -> EvidenceDecision:
    """Compare scopes, membership, versions and full canonical record contents."""
    # Revalidate mutable Pydantic input before issuing an internal receipt.
    request = LessonRequest.model_validate(request.model_dump())
    query = request.attainment_query
    if request.operation != "ATTAINMENT_COUNT" or query is None:
        raise ValueError("Evidence checking requires an attainment request")
    if request.course_id != query.course_id:
        return _reject("SCOPE_MISMATCH")
    canonical = authority.resolve_attainment(
        course_id=query.course_id, assessment_id=query.assessment_id,
        criterion_id=query.criterion_id, cohort_id=query.cohort_id,
    )
    if canonical is None:
        return _reject("MISSING_AUTHORITY_RECORD")
    if canonical.scope.scope_key() != query.scope_key():
        raise EvidenceAuthorityError("Authority returned an assessment outside the requested scope")
    if query.criterion_version != canonical.scope.criterion_version:
        return _reject("CRITERION_VERSION_MISMATCH")
    if set(query.expected_student_ids) != set(canonical.expected_student_ids):
        return _reject("COHORT_MISMATCH")
    snapshot = request.evidence_snapshot
    if query.cohort_revision != canonical.cohort_revision:
        return _reject("COHORT_REVISION_MISMATCH")
    if snapshot is None:
        return _reject("MISSING_SNAPSHOT")
    if snapshot.scope_key() != canonical.scope.scope_key():
        return _reject("SCOPE_MISMATCH")
    if snapshot.criterion_version != canonical.scope.criterion_version:
        return _reject("CRITERION_VERSION_MISMATCH")
    if snapshot.cohort_revision != canonical.cohort_revision:
        return _reject("COHORT_REVISION_MISMATCH")
    pinned = canonical.snapshot
    if any((item.snapshot_id, item.snapshot_revision) != (pinned.snapshot_id, pinned.snapshot_revision)
           for item in (query, snapshot)):
        return _reject("STALE_SNAPSHOT", [pinned.snapshot_id])
    rejection = _record_issue(snapshot, canonical)
    if rejection is not None:
        return rejection
    return EvidenceDecision(verified=_VerifiedAssessment(query.model_dump_json(), canonical.model_dump_json()))


def count_met(query: AttainmentQuery, verified: _VerifiedAssessment) -> AttainmentCountResult:
    """Count verified MET outcomes and cite every cohort record; no model call."""
    if not isinstance(verified, _VerifiedAssessment) or query.model_dump_json() != verified._query_json:
        raise ValueError("Counting requires gate-verified evidence for this query")
    records = sorted(verified.snapshot.records, key=lambda record: record.student_id)
    met_ids = [record.student_id for record in records if record.outcome == "MET"]
    return AttainmentCountResult(
        query=AttainmentQuery.model_validate_json(verified._query_json),
        met_count=len(met_ids), cohort_size=len(records), met_student_ids=met_ids,
        supporting_records=[
            AssessmentRecordRef(record_id=r.record_id, record_revision=r.record_revision, student_id=r.student_id)
            for r in records
        ],
    )


def validate_risk_context(
    request: LessonRequest, authority: EvidenceAuthority,
) -> RiskPreparationContext:
    """Verify the pinned risk context against authority; never recompute risk."""
    supplied = request.risk_context
    if request.operation != "PREPARE" or supplied is None:
        raise ValueError("Pinned risk context requires a preparation request")
    trusted = authority.resolve_risk(case_id=supplied.case_id)
    if trusted is None or trusted.course_id != request.course_id or trusted != supplied:
        raise ValueError("Risk context does not match the pinned authority decision")
    return trusted.model_copy(deep=True)
