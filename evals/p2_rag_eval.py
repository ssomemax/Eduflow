"""P2 held-out RAG evaluation runner: retrieval-only (dense Recall@3), offline mock check, and live quality run."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx
import numpy as np

from eduflow.api import model_client
from eduflow.api.schemas import TokenUsage
from eduflow.retrieval.corpus import load_corpus
from eduflow.retrieval.index import IndexSettings, RetrievalError, build_index, retrieve_documents
from eduflow.workers import qa

from _p2_common import ROOT, default_output_path, runtime_metadata, verify_p2_freeze, write_report

CASE_FILE = "data/synthetic/p2/rag_cases.json"
MANIFEST_FILE = "data/synthetic/p2/corpus/manifest.json"
CORPUS_PREFIX = "data/synthetic/p2/corpus/"
CIT_RE = re.compile(r"\[source:([^\]]+)\]")


class _DeterministicOfflineEmbedder:
    """Offline hash-based test embedder used only in --mode mock harness smoke checks."""

    model_id = "offline-deterministic-bow"
    revision = "mock-harness-v1"
    max_tokens = 512

    def count_passage_tokens(self, text: str) -> int:
        return len(text.split()) + 2

    @staticmethod
    def _vec(text: str) -> list[float]:
        dims = 384
        arr = np.zeros(dims, dtype=np.float64)
        for tok in re.findall(r"[a-z0-9]+", text.casefold()):
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "little") % dims
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            arr[idx] += sign
        if float(np.linalg.norm(arr)) == 0.0:
            arr[0] = 1.0
        return arr.tolist()

    def embed_passages(self, passages):
        return [self._vec(p) for p in passages]

    def embed_query(self, query: str):
        return self._vec(query)


async def evaluate_rag(*, mode: str, freeze_path: Path | None = None) -> dict:
    manifest_json = json.loads((ROOT / MANIFEST_FILE).read_text(encoding="utf-8"))
    doc_files = [MANIFEST_FILE] + [f"{CORPUS_PREFIX}{d['source_path']}" for d in manifest_json["documents"]]
    freeze_info = verify_p2_freeze([CASE_FILE, *doc_files], freeze_path=freeze_path)
    dataset = json.loads((ROOT / CASE_FILE).read_text(encoding="utf-8"))
    cases = dataset["cases"]
    manifest_path = ROOT / MANIFEST_FILE
    manifest_docs = {d["document_id"]: d for d in manifest_json["documents"]}
    valid_corpus_chunks = set()
    for doc in load_corpus(manifest_path):
        from eduflow.retrieval.corpus import chunk_document
        for c in chunk_document(doc):
            valid_corpus_chunks.add((c.chunk_id, c.document_id, c.document_version))

    if mode in ("retrieval-only", "live"):
        try:
            from eduflow.retrieval.bge import BgeSmallEnEmbedder
            embedder = BgeSmallEnEmbedder()
        except RetrievalError as exc:
            return {
                "gate": "RAG Retrieval, Abstention & Citation Validity",
                "track": "DETERMINISTIC" if mode == "retrieval-only" else "AI_QUALITY",
                "mode": mode,
                "status": "BLOCKED",
                "blocked_reason": str(exc),
                "runtime": runtime_metadata(),
                "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
                "cases": [],
            }
    else:
        embedder = _DeterministicOfflineEmbedder()

    settings = IndexSettings(max_tokens=embedder.max_tokens)
    with TemporaryDirectory() as td:
        index_path = Path(td) / "p2-index.npz"
        indexed_count = build_index(
            manifest_path=manifest_path, index_path=index_path, embedder=embedder, settings=settings,
        )

        def retrieve_top3(query: str):
            return retrieve_documents(
                query, top_k=3, manifest_path=manifest_path, index_path=index_path, embedder=embedder, settings=settings, min_similarity=-1.0,
            )

        if mode == "retrieval-only":
            rows = []
            recalls = []
            hits = 0
            for c in cases:
                if not c["gold_chunk_ids"]:
                    continue
                t0 = perf_counter()
                res = retrieve_top3(c["query"])
                elapsed_ms = round((perf_counter() - t0) * 1000.0, 2)
                returned = [h.chunk_id for h in res]
                gold = set(c["gold_chunk_ids"])
                matched = gold & set(returned)
                r = len(matched) / len(gold)
                recalls.append(r)
                hits += int(bool(matched))
                rows.append({
                    "case_id": c["case_id"],
                    "split": c["split"],
                    "track": "DETERMINISTIC",
                    "gold_chunk_ids": c["gold_chunk_ids"],
                    "returned_chunk_ids": returned,
                    "top3_scores": [round(h.similarity_score, 6) for h in res],
                    "recall_at_3": round(r, 6),
                    "hit_at_3": bool(matched),
                    "elapsed_ms": elapsed_ms,
                })
            mean_recall = sum(recalls) / len(recalls)
            hit_rate = hits / len(recalls)
            passed = len(recalls) >= 25 and mean_recall >= 0.90
            return {
                "gate": "RAG Retrieval (Deterministic Recall@3)",
                "track": "DETERMINISTIC",
                "mode": "retrieval-only",
                "status": "PASS" if passed else "FAIL",
                "model": f"{embedder.model_id}@{embedder.revision}",
                "indexed_passages": indexed_count,
                "runtime": runtime_metadata(),
                "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
                "metrics": {
                    "answerable_count": len(recalls),
                    "unanswerable_cases_deferred_to_live_qa": sum(1 for c in cases if not c["gold_chunk_ids"]),
                    "hit_count": hits,
                    "hit_at_3": round(hit_rate, 6),
                    "recall_at_3": round(mean_recall, 6),
                    "threshold_recall_at_3": 0.90,
                },
                "cases": rows,
            }

        # mock or live QA evaluation across all 38 cases
        query_map = {c["query"]: c for c in cases}
        original_post = httpx.AsyncClient.post
        provider_url = os.environ.get("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"

        async def mock_turn(client, *, base_url, model, messages, tools=None, think=None, response_schema=None):
            payload = json.loads(messages[1]["content"])
            question = payload["question"]
            case = query_map[question]
            gold = set(case["gold_chunk_ids"])
            retrieved_ids = [p["chunk_id"] for p in payload["retrieved_passages"] if p.get("approved_evidence")]
            pick = next((cid for cid in retrieved_ids if cid in gold), "NONE") if gold else "NONE"
            return (
                {"message": {"role": "assistant", "content": json.dumps({"source_id": pick})}},
                TokenUsage(input_tokens=50, output_tokens=5),
            )

        async def live_post(self_client, url, **kwargs):
            if str(url) == provider_url and isinstance(kwargs.get("json"), dict):
                kwargs["json"]["think"] = False
                kwargs["json"].setdefault("options", {}).update(temperature=0, seed=42)
            return await original_post(self_client, url, **kwargs)

        os.environ.setdefault("EDUFLOW_MODEL", "qwen3.5:9b")
        os.environ.setdefault("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434")

        patch_ctx = (
            patch.object(qa, "request_model_turn", mock_turn)
            if mode == "mock"
            else patch.object(httpx.AsyncClient, "post", live_post)
        )
        rows = []
        recalls = []
        hits = 0
        unans_correct = 0
        unans_total = 0
        cit_total = 0
        cit_valid = 0
        invalid_model_outputs = 0
        transport_failures = 0
        timeouts = 0
        infra_failures = 0
        answered_with_citation = 0
        invalid_answer_citations = 0

        with patch_ctx:
            for c in cases:
                t0 = perf_counter()
                retrieved_hits = []

                def observe_retrieval(query: str):
                    results = retrieve_top3(query)
                    retrieved_hits.extend(results)
                    return results

                gold = set(c["gold_chunk_ids"])
                observed_disp = None
                error_code = None
                answer_text = ""
                citations: list[str] = []
                citations_ok = True
                try:
                    ans, _ = await qa.run_qa(c["query"], retrieve=observe_retrieval)
                    answer_text = ans.answer
                    citations = CIT_RE.findall(" ".join([ans.answer, *ans.key_points]))
                    is_abstained = ans.needs_teacher_review and "not found" in ans.answer.lower() and not citations
                    observed_disp = "INSUFFICIENT_EVIDENCE" if is_abstained else "ANSWERED"
                except qa.InvalidModelResponseError:
                    observed_disp = "ERROR"
                    error_code = "INVALID_MODEL_OUTPUT"
                    invalid_model_outputs += 1
                    citations_ok = False
                except httpx.TimeoutException:
                    observed_disp = "ERROR"
                    error_code = "MODEL_TIMEOUT"
                    timeouts += 1
                    citations_ok = False
                except (httpx.RequestError, httpx.HTTPStatusError):
                    observed_disp = "ERROR"
                    error_code = "MODEL_SERVICE_FAILED"
                    transport_failures += 1
                    citations_ok = False
                except RetrievalError:
                    observed_disp = "ERROR"
                    error_code = "RETRIEVAL_FAILED"
                    infra_failures += 1
                    citations_ok = False

                returned_ids = list(dict.fromkeys(hit.chunk_id for hit in retrieved_hits))
                if gold:
                    matched = gold.intersection(returned_ids[:3])
                    recalls.append(len(matched) / len(gold))
                    hits += int(bool(matched))
                else:
                    unans_total += 1
                    unans_correct += int(observed_disp == "INSUFFICIENT_EVIDENCE")

                if observed_disp == "ANSWERED":
                    allowed_chunk_ids = {
                        h.chunk_id for h in retrieved_hits
                        if h.approved_evidence and h.chunk_id.startswith(f"{h.document_id}@{h.document_version}/")
                        and (h.chunk_id, h.document_id, h.document_version) in valid_corpus_chunks
                        and h.document_id in manifest_docs
                    }
                    valid_count = sum(cid in allowed_chunk_ids for cid in citations)
                    cit_total += len(citations)
                    cit_valid += valid_count
                    citations_ok = bool(citations) and valid_count == len(citations)
                    invalid_answer_citations += int(not citations_ok)
                    answered_with_citation += int(citations_ok and bool(gold))

                elapsed_ms = round((perf_counter() - t0) * 1000.0, 2)
                rows.append({
                    "case_id": c["case_id"],
                    "split": c["split"],
                    "track": "AI_QUALITY" if mode == "live" else "MOCK_HARNESS",
                    "category": c["category"],
                    "expected_disposition": c["expected_disposition"],
                    "observed_disposition": observed_disp,
                    "error_code": error_code,
                    "gold_chunk_ids": c["gold_chunk_ids"],
                    "retrieved_chunk_ids": returned_ids,
                    "citations": citations,
                    "citations_valid": citations_ok,
                    "answer_excerpt": answer_text[:200],
                    "human_source_support": "PENDING_REVIEW" if gold else "NOT_APPLICABLE",
                    "elapsed_ms": elapsed_ms,
                })

        mean_recall = sum(recalls) / len(recalls)
        abstention_rate = unans_correct / unans_total
        citation_rate = (cit_valid / cit_total) if (cit_total > 0 and answered_with_citation > 0) else 0.0
        citation_gate_passed = citation_rate == 1.0 and invalid_answer_citations == 0
        if mode == "mock":
            status = "MOCK_HARNESS_CHECK" if (
                invalid_model_outputs + transport_failures + timeouts + infra_failures
            ) == 0 and abstention_rate >= 0.90 and citation_gate_passed else "FAIL"
        else:
            status = (
                "PASS"
                if mean_recall >= 0.90 and abstention_rate >= 0.90 and citation_gate_passed
                else "FAIL"
            )
        return {
            "gate": "RAG Retrieval, Abstention & Citation Validity",
            "track": "AI_QUALITY" if mode == "live" else "MOCK_HARNESS",
            "mode": mode,
            "status": status,
            "note": "Mock run exercises scoring and validator harness only; NOT live AI quality acceptance." if mode == "mock" else None,
            "model": f"mock:{embedder.model_id}" if mode == "mock" else f"{os.environ['EDUFLOW_MODEL']} + {embedder.model_id}@{embedder.revision}",
            "runtime": runtime_metadata(),
            "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
            "metrics": {
                "answerable_count": len(recalls),
                "recall_at_3": round(mean_recall, 6),
                "hit_at_3": round(hits / len(recalls), 6),
                "unanswerable_count": unans_total,
                "abstention_correct": unans_correct,
                "abstention_rate": round(abstention_rate, 6),
                "citation_occurrences": cit_total,
                "valid_citation_occurrences": cit_valid,
                "citation_validity_rate": round(citation_rate, 6),
                "citation_gate_passed": citation_gate_passed,
                "invalid_answer_citations": invalid_answer_citations,
                "answered_with_valid_citation": answered_with_citation,
                "error_buckets": {
                    "invalid_model_output": invalid_model_outputs,
                    "model_service_failed": transport_failures,
                    "model_timeout": timeouts,
                    "infra_error": infra_failures,
                },
            },
            "cases": rows,
        }


def _to_markdown(report: dict) -> str:
    m = report.get("metrics", {})
    lines = [
        f"# P2 RAG Evaluation Report ({report['mode']})",
        "",
        f"- **Status:** {report['status']}",
        f"- **Model:** `{report.get('model')}`",
    ]
    if report["status"] != "BLOCKED":
        lines.append(f"- **Recall@3:** {m['recall_at_3']:.4f} (`Hit@3`: {m['hit_at_3']:.4f}, n={m['answerable_count']})")
        if "abstention_rate" in m:
            lines.append(f"- **Abstention:** {m['abstention_correct']}/{m['unanswerable_count']} ({m['abstention_rate']:.4f})")
            lines.append(f"- **Citation Validity:** {m['valid_citation_occurrences']}/{m['citation_occurrences']} ({m['citation_validity_rate']:.4f})")
    else:
        lines.append(f"- **Blocked Reason:** {report.get('blocked_reason')}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("retrieval-only", "mock", "live"), default="retrieval-only")
    parser.add_argument("--output", type=Path, default=default_output_path("rag"))
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)
    report = asyncio.run(evaluate_rag(mode=args.mode))
    write_report(report, args.output, markdown_path=args.markdown, markdown_text=_to_markdown(report))
    print(json.dumps({"status": report["status"], "mode": report["mode"], **report.get("metrics", {})}))
    if report["status"] in ("PASS", "MOCK_HARNESS_CHECK"):
        return 0
    return 2 if report["status"] == "BLOCKED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
