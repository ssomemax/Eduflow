"""Controlled D5 repair evaluation through the real API and local model."""
import argparse
import asyncio
import contextlib
import io
import json
import os
import re
import runpy
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

import httpx
import torch

from eduflow.api.api import app
from eduflow.retrieval.bge import BgeSmallEnEmbedder
from eduflow.workers import qa

ROOT = Path(__file__).resolve().parents[1]
BASE = runpy.run_path(str(ROOT / "evals/d5_smoke.py"))


def summarize(rows):
    positives = [r for r in rows if r["gold"]]
    negatives = [r for r in rows if not r["gold"]]
    return {
        "answerable": len(positives),
        "post_selection_hits": sum(bool(set(r["selected"]) & set(r["gold"])) for r in positives),
        "post_selection_recall": sum(
            len(set(r["selected"]) & set(r["gold"])) / len(r["gold"]) for r in positives
        ) / len(positives),
        "negative_count": len(negatives),
        "selection_abstentions": sum(r["selected_none"] for r in negatives),
        "api_abstentions": sum(r["abstained"] for r in negatives),
        "false_evidence_acceptance": sum(bool(r["selected"]) for r in negatives),
        "invalid_outputs": sum(r["http"] == 502 for r in rows),
        "http_errors": sum(r["http"] != 200 for r in rows),
        "citation_occurrences": sum(len(r["citations"]) for r in rows),
        "valid_citation_occurrences": sum(len(r["citations"]) for r in rows if r["citations_valid"]),
        "model_calls": sum(len(r["calls"]) for r in rows),
        "duration_ms": sum(r["duration_ms"] for r in rows),
        "known_input_tokens": sum(
            c["usage"]["input_tokens"] or 0 for r in rows for c in r["calls"]
        ),
        "known_output_tokens": sum(
            c["usage"]["output_tokens"] or 0 for r in rows for c in r["calls"]
        ),
        "missing_input_counts": sum(
            c["usage"]["input_tokens"] is None for r in rows for c in r["calls"]
        ),
        "missing_output_counts": sum(
            c["usage"]["output_tokens"] is None for r in rows for c in r["calls"]
        ),
    }


async def main(output):
    torch.set_num_threads(2)
    embedder = BgeSmallEnEmbedder()
    cases = json.loads((ROOT / "evals/d5_smoke_cases.json").read_text(encoding="utf-8"))
    fresh = json.loads((ROOT / "evals/d5_repair_validation_cases.json").read_text(encoding="utf-8"))
    original_post = httpx.AsyncClient.post
    original_turn = qa.request_model_turn
    original_execute = qa.execute_tool_call
    result = {"configuration": {
        "model": "qwen3.5:9b", "think": False, "temperature": 0, "seed": 42,
        "timeout": 45, "embedder": embedder.model_id, "revision": embedder.revision,
    }, "tracks": {}}
    with TemporaryDirectory() as folder:
        directory = Path(folder)
        options = dict(manifest_path=BASE["MANIFEST"], index_path=directory / "index.npz",
                       embedder=embedder, settings=BASE["IndexSettings"](embedder.max_tokens))
        BASE["build_index"](**options)
        threshold = BASE["calibrate"](BASE["collect"](cases["development"], options))
        result["historical_cutoff"] = threshold
        os.environ.update(EDUFLOW_MODEL="qwen3.5:9b", EDUFLOW_MODEL_TIMEOUT_SECONDS="45",
                          EDUFLOW_OLLAMA_URL="http://127.0.0.1:11434",
                          EDUFLOW_RETRIEVAL_INDEX=str(options["index_path"]),
                          EDUFLOW_RETRIEVAL_MANIFEST=str(options["manifest_path"]))
        calls, executions = [], []
        async def controlled_post(client, url, **kwargs):
            if str(url) == "http://127.0.0.1:11434/api/chat":
                kwargs["json"].update(think=False, options={"temperature": 0, "seed": 42})
            return await original_post(client, url, **kwargs)
        async def observe_turn(*args, **kwargs):
            payload, usage = await original_turn(*args, **kwargs)
            message = payload.get("message", {})
            entry = {"role": message.get("role"), "usage": usage.model_dump(),
                     "tools": [c.get("function", {}).get("name") for c in message.get("tool_calls", [])]}
            try:
                data = json.loads(message.get("content", ""))
                entry["source_id"] = data.get("source_id") if isinstance(data, dict) else None
            except (ValueError, TypeError):
                entry["source_id"] = None
            calls.append(entry)
            return payload, usage
        def observe_execution(*args, **kwargs):
            value = original_execute(*args, **kwargs)
            executions.append({"name": args[0].function.name, "status": value.get("status")})
            return value
        with patch.object(httpx.AsyncClient, "post", controlled_post), patch.object(
            qa, "request_model_turn", observe_turn
        ), patch.object(qa, "execute_tool_call", observe_execution):
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                async def run_case(case_id, question, gold):
                    calls.clear()
                    executions.clear()
                    hits = app.state.document_retriever(question)
                    sink = io.StringIO()
                    started = monotonic()
                    with contextlib.redirect_stderr(sink):
                        response = await client.post("/chat", json={"message": question})
                    body = response.json()
                    answer = body.get("result", {})
                    citations = re.findall(r"\[source:([^\]]+)\]", " ".join(
                        [answer.get("answer", ""), *answer.get("key_points", [])]
                    ))
                    allowed = {h.chunk_id for h in hits if h.approved_evidence and
                               h.chunk_id.startswith(f"{h.document_id}@{h.document_version}/")}
                    selected = [c["source_id"] for c in calls if c["source_id"] not in (None, "NONE")]
                    row = dict(id=case_id, gold=gold, http=response.status_code,
                        raw_top3=[{"id":h.chunk_id, "score":h.similarity_score} for h in hits],
                        selected=selected, selected_none=bool(calls and calls[-1]["source_id"]=="NONE"),
                        abstained=response.status_code==200 and answer.get("needs_teacher_review") is True
                            and "not found" in answer.get("answer","").lower(),
                        citations=citations, citations_valid=all(c in allowed for c in citations),
                        calls=list(calls), tools=list(executions), usage=body.get("usage"),
                        duration_ms=round((monotonic()-started)*1000,2),
                        schema_valid=response.status_code==200)
                    print(case_id, row["http"], selected, row["abstained"], flush=True)
                    return row
                for name, queries in (
                    ("original", cases["smoke"]),
                    ("fresh", [(c["query"],c["gold_chunk_ids"]) for c in fresh["cases"]]),
                ):
                    raw = BASE["collect"](queries, options)
                    rows = [await run_case(f"{name}-{i}", q, g) for i,(q,g) in enumerate(queries,1)]
                    result["tracks"][name] = {
                        "raw": {k:v for k,v in BASE["score"](raw,-1).items() if k!="cases"},
                        "cutoff": {k:v for k,v in BASE["score"](raw,threshold).items() if k!="cases"},
                        "summary": summarize(rows), "cases":rows,
                    }
                    output.write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
                questions = ["When does EP0736 meet?"]*3 + [
                    "What time does EP0732 meet?", "Which room is EP0104 held in?",
                    "When does ZZ9999 meet?", "For EP0736, what share comes from quizzes?",
                    "Could I get my tuition back if I leave before the first class?",
                    "Does an attendance reflection have a minimum word count?",
                ]
                result["live_matrix"] = [await run_case(f"live-{i}",q,[]) for i,q in enumerate(questions,1)]
                security = [BASE["check_adversarial"](a,options,threshold,directory/f"attack-{i}")
                            for i,a in enumerate(cases["adversarial"],1)]
                result["security"] = security
                attack = directory/"attack-1"
                app.state.document_retriever = lambda query: BASE["retrieve_documents"](
                    query,manifest_path=attack/"manifest.json",index_path=attack/"index.npz",
                    embedder=embedder,settings=options["settings"],min_similarity=-1)
                result["adversarial_live"] = await run_case("live-attack",cases["adversarial"][0]["query"],[])
    output.write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    asyncio.run(main(parser.parse_args().output))
