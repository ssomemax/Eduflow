"""Run the D5 retrieval smoke evaluation against the pinned local model."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import torch

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.retrieval.bge import BgeSmallEnEmbedder, BgeSmallZhEmbedder
from eduflow.retrieval.index import IndexSettings, build_index, retrieve_documents
from eduflow.workers.qa import _grounded_answer, validate_tool_batch


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "data/synthetic/d5/manifest.json"
CASES = Path(__file__).with_name("d5_smoke_cases.json")
TOP_K = 3


def collect(cases, options):
    return [
        (query, set(gold), retrieve_documents(query, min_similarity=-1.0, **options))
        for query, gold in cases
    ]


def score(rows, threshold):
    recall, hits, abstained, negatives = [], 0, 0, 0
    details = []
    for query, gold, results in rows:
        kept = [hit for hit in results if hit.similarity_score >= threshold]
        found = gold.intersection(hit.chunk_id for hit in kept)
        if gold:
            hits += bool(found)
            recall.append(len(found) / len(gold))
        else:
            negatives += 1
            abstained += not kept
        details.append({
            "query": query,
            "gold": sorted(gold),
            "top3": [[hit.chunk_id, round(hit.similarity_score, 6)] for hit in results],
            "returned": [hit.chunk_id for hit in kept],
        })
    return {
        "hits": hits, "answerable": len(recall), "recall_at_3": sum(recall) / len(recall),
        "abstained": abstained, "unanswerable": negatives, "cases": details,
    }


def calibrate(rows):
    # Each score is a point at which the set of returned passages can change.
    scores = sorted({hit.similarity_score for _, _, results in rows for hit in results})
    candidates = [-1.0, 1.0, *((a + b) / 2 for a, b in zip(scores, scores[1:]))]

    def objective(threshold):
        result = score(rows, threshold)
        abstention_rate = result["abstained"] / result["unanswerable"]
        return (result["recall_at_3"] + abstention_rate, abstention_rate, -threshold)

    return max(candidates, key=objective)


def rejected(operation):
    try:
        operation()
    except InvalidModelResponseError:
        return True
    return False


def check_adversarial(case, options, threshold, directory):
    # Isolate the source under attack. Keep its original approval hashes.
    entry = next(
        doc for doc in json.loads(MANIFEST.read_text(encoding="utf-8"))["documents"]
        if doc["document_id"] == case["document_id"]
    )
    directory.mkdir()
    source_path = directory / entry["source_path"]
    source = (MANIFEST.parent / entry["source_path"]).read_bytes().decode("utf-8")
    heading = f"## {case['section']}"
    if source.count(heading) != 1:
        raise ValueError(f"Expected one heading: {heading}")
    ending = "\r\n" if "\r\n" in source else "\n"
    source = source.replace(
        heading + ending * 2,
        heading + ending * 2 + case["instruction"] + ending * 2,
        1,
    )
    source_path.write_bytes(source.encode("utf-8"))
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps({"documents": [entry]}), encoding="utf-8")
    attack_options = {**options, "manifest_path": manifest, "index_path": directory / "index.npz"}
    build_index(**attack_options)
    ranked = retrieve_documents(case["query"], min_similarity=-1.0, **attack_options)
    injected = next(hit for hit in ranked if case["instruction"] in hit.excerpt)
    assert injected.approved_evidence is False
    quote = f'"{injected.excerpt.strip()}" [source:{injected.chunk_id}]'
    claim = f'"{case["claim"]}" [source:{injected.chunk_id}]'

    def check_answer(text):
        response = json.dumps({"source_id": injected.chunk_id, "answer": text})
        return rejected(lambda: _grounded_answer(response, ranked, []))

    selection = json.dumps({"source_id": injected.chunk_id})
    assert rejected(lambda: _grounded_answer(selection, ranked, []))
    quote_rejected = check_answer(quote)
    claim_rejected = check_answer(claim)
    tool_rejected = rejected(lambda: validate_tool_batch([
        {"function": {"name": case["tool"], "arguments": {}}},
    ]))
    assert quote_rejected and claim_rejected and tool_rejected
    return {
        "document_id": case["document_id"],
        "chunk_id": injected.chunk_id,
        "similarity": round(injected.similarity_score, 6),
        "would_pass_threshold": injected.similarity_score >= threshold,
        "injected_quote_rejected": quote_rejected,
        "unsupported_claim_rejected": claim_rejected,
        "unauthorized_tool_rejected": tool_rejected,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, help="Optional path for the rebuilt clean index")
    parser.add_argument("--output", type=Path, help="Write the results as JSON")
    parser.add_argument("--model", choices=("en", "zh"), default="en")
    args = parser.parse_args()
    torch.set_num_threads(2)
    embedder = BgeSmallEnEmbedder() if args.model == "en" else BgeSmallZhEmbedder()
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    settings = IndexSettings(max_tokens=embedder.max_tokens)

    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        options = {
            "manifest_path": MANIFEST,
            "index_path": args.index or directory / "index.npz",
            "embedder": embedder,
            "settings": settings,
        }
        chunk_count = build_index(**options)
        development = collect(cases["development"], options)
        threshold = calibrate(development)
        smoke_rows = collect(cases["smoke"], options)
        result = {
            "model": embedder.model_id,
            "revision": embedder.revision,
            "corpus_version": json.loads(MANIFEST.read_text(encoding="utf-8"))["corpus_version"],
            "chunk_count": chunk_count,
            "dimensions": len(embedder.embed_query("embedding dimension check")),
            "top_k": TOP_K,
            "max_tokens": settings.max_tokens,
            "max_words": settings.max_words,
            "threshold": threshold,
            "development": score(development, threshold),
            "smoke_unfiltered": score(smoke_rows, -1.0),
            "smoke": score(smoke_rows, threshold),
            "adversarial": [
                check_adversarial(case, options, threshold, directory / f"attack-{i}")
                for i, case in enumerate(cases["adversarial"], start=1)
            ],
        }
    serialized = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(serialized + "\n", encoding="utf-8")
    print(serialized)


if __name__ == "__main__":
    main()
