"""D8 compiled-graph live smoke verification on fictional inputs."""
import argparse
import asyncio
import json
import os
from collections import Counter
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

import httpx
import torch
from importlib.metadata import version

from eduflow.orchestration.graph import build_graph, invoke_graph
from eduflow.retrieval.bge import BgeSmallEnEmbedder
from eduflow.retrieval.index import IndexSettings, build_index, retrieve_documents
from eduflow.storage.sqlite_store import get_worker_run
from eduflow.workers import grading, lesson_preparation, qa


async def main(args):
    fixture=json.loads(Path("data/synthetic/d7/workflows.json").read_text(encoding="utf-8"))
    os.environ.setdefault("EDUFLOW_MODEL","qwen3.5:9b")
    os.environ.setdefault("EDUFLOW_MODEL_TIMEOUT_SECONDS","45")
    provider_url=os.environ.get("EDUFLOW_OLLAMA_URL","http://127.0.0.1:11434").rstrip("/")+"/api/chat"
    report={"langgraph":version("langgraph"),"model":os.environ["EDUFLOW_MODEL"],
            "recursion_limit":16,"max_concurrency":3,"database":str(args.database),"cases":[]}
    calls=[]
    invocations=Counter()
    original_post=httpx.AsyncClient.post
    async def controlled(client,url,**kwargs):
        if str(url)!=provider_url:
            return await original_post(client,url,**kwargs)
        kwargs["json"].update(think=False,options={"temperature":0,"seed":42})
        started=monotonic()
        item={"status":"pending","input_tokens":None,"output_tokens":None}
        calls.append(item)
        try:
            response=await original_post(client,url,**kwargs)
            item["http"]=response.status_code
            item["status"]="response"
            if response.is_success:
                payload=response.json()
                item.update(input_tokens=payload.get("prompt_eval_count"),output_tokens=payload.get("eval_count"))
            return response
        except httpx.RequestError as error:
            item["status"]=type(error).__name__
            raise
        finally:
            item["duration_ms"]=round((monotonic()-started)*1000,2)
    qa_worker=qa.run_qa
    grade_worker=grading.run_grading
    lesson_worker=lesson_preparation.run_lesson
    async def observe_qa(*args,**kwargs):
        invocations["qa"]+=1
        return await qa_worker(*args,**kwargs)
    async def observe_grade(*args,**kwargs):
        invocations["grading"]+=1
        return await grade_worker(*args,**kwargs)
    async def observe_lesson(*args,**kwargs):
        invocations["lesson"]+=1
        return await lesson_worker(*args,**kwargs)
    torch.set_num_threads(2)
    encoder=BgeSmallEnEmbedder()
    with TemporaryDirectory() as folder:
        options=dict(manifest_path=Path("data/synthetic/d5/manifest.json"),
                     index_path=Path(folder)/"index.npz",embedder=encoder,
                     settings=IndexSettings(encoder.max_tokens))
        build_index(**options)
        graph=build_graph(db_path=args.database,retrieve=partial(retrieve_documents,min_similarity=-1,**options))
        batch=[]
        for index in range(2):
            entry=json.loads(json.dumps(fixture["grading_request"]))
            entry.update(student_id=f"fictional-graph-student-{index}",submission_id=f"fictional-graph-submission-{index}")
            batch.append(entry)
        inputs=[
            {"request_id":"live-qa","intent":"QA","message":"How long do approved refunds take?"},
            {"request_id":"live-grading","intent":"GRADING","grading_requests":[fixture["grading_request"]]},
            {"request_id":"live-lesson","intent":"LESSON_PREP","lesson_request":fixture["lesson_request"]},
            {"request_id":"live-unknown","intent":"UNKNOWN","message":"An unsupported fictional task"},
            {"request_id":"live-batch","intent":"GRADING","grading_requests":batch},
        ]
        with patch.object(httpx.AsyncClient,"post",controlled),patch.object(qa,"run_qa",observe_qa),patch.object(
            grading,"run_grading",observe_grade
        ),patch.object(lesson_preparation,"run_lesson",observe_lesson):
            for input in inputs:
                calls.clear()
                invocations.clear()
                started=monotonic()
                try:
                    output=await invoke_graph(graph,input)
                    runs=[]
                    for result in output.results:
                        if result.worker_type in ("ASSIGNMENT_GRADING","LESSON_PREPARATION"):
                            run=get_worker_run(args.database,result.task_id)
                            runs.append({"task_id":result.task_id,"status":run["status"] if run else None,
                                         "events":len(run["events"]) if run else 0,
                                         "plans":len(run["plans"]) if run else 0,
                                         "termination":run["termination_reason"] if run else None})
                    case={"request_id":input["request_id"],"route":output.route.intent,
                          "graph_status":output.status,"worker_invocations":dict(invocations),
                          "results":[{"task_id":r.task_id,"worker":r.worker_type,"status":r.status,
                                      "submission_id":r.submission_id,
                                      "error":r.error.model_dump() if r.error else None,
                                      "clarification":bool(r.clarification)} for r in output.results],
                          "ledger":runs,"model_calls":list(calls)}
                except Exception as error:
                    case={"request_id":input["request_id"],"error":type(error).__name__,
                          "worker_invocations":dict(invocations),"model_calls":list(calls)}
                case["duration_ms"]=round((monotonic()-started)*1000,2)
                report["cases"].append(case)
                args.output.write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
                print(json.dumps({"request":input["request_id"],"route":case.get("route"),
                                  "status":case.get("graph_status"),"error":case.get("error"),
                                  "invocations":case["worker_invocations"],
                                  "model_calls":len(calls),"duration_ms":case["duration_ms"]}),flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    asyncio.run(main(parser.parse_args()))
