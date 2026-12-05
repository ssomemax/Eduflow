# P2 demo runbook

Use a Windows PowerShell terminal at the repository root. The engineering freeze is `27cb020b5c4456998df7d636228bce7e86b0eee3`. Run 4 passed 6/8 P2 domains. Grading and Lesson Prep missed their live quality gates. Record `git rev-parse HEAD` and `git status --short` when preparing the eventual GitHub recording, and identify the published revision there. Review the recorded gate outcomes before introducing the demo. [P2 acceptance report](../evals/P2_ACCEPTANCE_REPORT.md)

## Assignment workspace demo

From the repository root, launch the browser demo with the built-in synthetic assignment. The launcher starts a local server, creates a disposable database and uses deterministic model replies.

```powershell
& .\.venv\Scripts\python.exe -B scripts/workspace_demo.py
```

Open [the local workspace](http://127.0.0.1:8000/workspace). The guide starts in Chinese and the header switches between Chinese and English. The launcher prints the three temporary demo role credentials. Use `--port` if port 8000 is in use.

| Page | Demo token | Walkthrough |
| --- | --- | --- |
| 事件 / Events | `demo-event-source` | Choose the equivalent-fractions example and submit it. Replay it to get the same event and run IDs. |
| 运行 / Work | `demo-operator` | Open the grading run and follow its proposal link. |
| 审核 / Reviews | `demo-reviewer` | Inspect the rubric, submission evidence and proposed score. Approve, record the grade as a separate step, then replay execution to see the original receipt. |

An optional `--data-dir` accepts the extracted synthetic `eduflow-demo-data` pack for the separate current and superseded revision examples. Stop the launcher with Ctrl+C to discard the demo stores. The regular FastAPI server uses its own configured roles, data, and model.

## Gemini benchmark

The browser demo and deterministic transcript run offline. The cloud benchmark uses an existing Google AI Studio project's quota and the frozen synthetic cases.

Set `GEMINI_API_KEY` in the server environment. If you saved it as a Windows user variable, load it into the terminal that starts the evaluator. The runner selects `EDUFLOW_MODEL_PROVIDER=gemini` and `EDUFLOW_MODEL=gemini-3.8-flash`, fixes the evaluation settings, and uses the configured model through Google's OpenAI-compatible endpoint. [Google Gemini compatibility](https://ai.google.dev/gemini-api/docs/openai)

```powershell
$py = (Resolve-Path .venv/Scripts/python.exe).Path
if (!$env:GEMINI_API_KEY) {
    $env:GEMINI_API_KEY = [Environment]::GetEnvironmentVariable('GEMINI_API_KEY', 'User')
}
$dev = Join-Path $env:TEMP ('eduflow-cloud-dev-' + [guid]::NewGuid().ToString('N'))
$full = Join-Path $env:TEMP ('eduflow-cloud-full-' + [guid]::NewGuid().ToString('N'))
& $py -B evals/p2_cloud_eval.py --phase dev --output-dir $dev
if ($LASTEXITCODE -ne 0) { throw "DEV evaluation stopped. Read $dev\summary.json." }
& $py -B evals/p2_cloud_eval.py --phase full --dev-report (Join-Path $dev 'summary.json') --output-dir $full
```

DEV checks grading JSON, routing, a tool round trip and lesson preparation independently of the frozen cases. The full run requires a passing DEV report for the same adapter and model. Its summary identifies the base commit and evaluated working-tree hash, stores the original gate reports, and records HTTP status, timings and token counts without request headers or bodies. Authentication, billing or quota failures stop further Gemini calls. Run the engineering gates without cloud access using `--phase offline` and a fresh output directory. [Gemini evaluation record](../evals/CLOUD_EVAL_RUN5.md)

## Offline walkthrough

```powershell
uv sync --frozen --python 3.12
$eduPython = (Resolve-Path .venv/Scripts/python.exe).Path
$demoEvidence = Join-Path $env:TEMP ('eduflow-demo-evidence-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $demoEvidence | Out-Null
& $eduPython -B scripts/p2_demo.py --mode deterministic 1> (Join-Path $demoEvidence 'demo.json') 2> (Join-Path $demoEvidence 'usage.log')
if ($LASTEXITCODE -ne 0) { throw "Demo failed. See $demoEvidence" }
$demo = Get-Content -Raw (Join-Path $demoEvidence 'demo.json') | ConvertFrom-Json
$demo.commit
$demo.adapter
$demo.effects
& $eduPython -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function tests/test_p2_demo.py
```

The driver calls the public FastAPI routes in-process through its ASGI transport and invokes the real CLI command dispatcher with JSON stdin. It gives the two interfaces separate business and checkpoint SQLite stores seeded with equivalent synthetic inputs. FastAPI starts and stops through its application lifespan. The CLI opens its database independently after the main API session closes. The command pins its operations to temporary files, uses in-memory synthetic credentials, and deletes the stores and index on exit. The captured transcript and usage log are available at the directory printed by `$demoEvidence`.

The offline adapter returns structured fixture responses at the model HTTP boundary. Application parsing, tools, SQLite, scheduler, Triggers and approval still execute. The demo uses the D5 development corpus and the `DEV-RISK-01` development fixture. The demo reopens the persisted conversation messages and student fact after the FastAPI lifespan exits. Fault workloads use controlled read-only Worker doubles in both modes. Their injected timeout is 100 ms. The production defaults remain 60 s Worker, 30 s model call and 15 s shutdown grace.

## Recording sequence

Run the walkthrough to generate a transcript. Display these fields in order. IDs and timestamps vary by invocation.

| Show | PowerShell after loading `$demo` | What to point out |
| --- | --- | --- |
| Code and mode | `$demo.commit; $demo.adapter; $demo.corpus` | Synthetic development fixtures and adapter identity. Keep credentials out of the recording. |
| HTTP and CLI routing | `$demo.routing.dispatch; $demo.routing.clarification; $demo.interfaces.cli_trace.dispatch` | `POST /requests` and CLI `request submit` dispatch the same direct lesson Worker. Clarification has zero task IDs. Both interfaces reject an invalid request as `INVALID_INPUT`. |
| RAG and tools | `$demo.rag \| ConvertTo-Json -Depth 12` | Show the exact versioned refund excerpt, unsupported-question abstention, the executed `get_course_schedule` call, and rejected invalid and disallowed tool inputs. The driver records and reopens four conversation messages and one synthetic student fact through the SQLite storage helpers. The full-mode `/chat` request takes a message and requires operator authorization. |
| Concurrency and backpressure | `$demo.scheduler \| Select-Object peak_active,queued,overflow,isolated_results` | Three overlapping Workers, 32 waiting, and one `QUEUE_FULL` scheduler rejection with no task row. All 35 results returned their own markers. |
| Assignment approval | `$demo.assignment \| Select-Object intake,event,approval,before_approval,before_denial,decision,receipt,one_grade_write,state_after_rejection \| ConvertTo-Json -Depth 18` | Trace durable assignment-event receipt, criterion-level draft in `$demo.assignment.task.result`, zero grade writes while pending, verified reviewer decision, and the same receipt on replay. Show the independent CLI rejection in `$demo.interfaces.cli_trace` and zero effects in that store. |
| Academic risk | `$demo.risk \| Select-Object case_id,event,scoped_citations,approval,decision,receipt,replay_same_receipt,event_replay \| ConvertTo-Json -Depth 18` | Both risk reasons for `DEV-RISK-01`, SQLite evidence authority, scoped `risk:` citations, authorized local simulated delivery, original receipt on replay, and no second dispatch. |
| Fault and restart audit | `$demo.scheduler \| Select-Object timeout,http_timeout,fault,sibling,restart,restart_queued \| ConvertTo-Json -Depth 18` | Both HTTP `GET /tasks/timeout` and CLI `task status timeout` expose the same committed timeout. The fault is isolated from the successful sibling. A disposable subprocess is stopped during work. On reopening, its abandoned running and queued records become `PROCESS_INTERRUPTED` before intake and neither is replayed. |
| Effects and acceptance | `$demo.effects` | Exactly one approved grade mutation and one approved simulated message, with zero unauthorized or duplicate effects. Show the archived Grading FAIL and Lesson findings alongside the engineering evidence. |

## Optional live recording

Use this only in a separately authorized recording session. Op 4 closeout verifies the demo in deterministic mode. Live mode uses the same development scenarios, with real local Ollama turns and the cached pinned dense embedder. It requires a human to review each proposed action at the terminal and type the requested `APPROVE` or `REJECT`. If the proposed content is inaccurate, stop at the prompt. The run also stops on an unexpected model outcome or timeout. Retain that evidence with the recording attempt.

With the frozen Python environment ready, prepare the optional local embedding runtime and cache once. Use the default Hugging Face cache or an existing site cache.

```powershell
uv pip install --python $eduPython --index-url https://download.pytorch.org/whl/cpu 'torch==2.15.0+cpu'
uv pip install --python $eduPython 'transformers==4.57.6' 'huggingface-hub==0.36.2'
& $eduPython -B -c "from huggingface_hub import snapshot_download; snapshot_download('BAAI/bge-small-en-v1.5', revision='5c38ec7c405ec4b44b94cc5a9bb96e735b38267a', allow_patterns=['model.safetensors','config.json','tokenizer.json','tokenizer_config.json','vocab.txt','special_tokens_map.json'])"
```

Start Ollama **0.40.18** locally with the pinned `qwen3.5:9b` model installed. Confirm the full digest matches the acceptance report. Warm the model with a separate synthetic prompt, then confirm 4096 context and 100% GPU offload. The live driver checks the loaded digest, context and offload before issuing a demo turn.

```powershell
(Invoke-RestMethod 'http://127.0.0.1:11434/api/tags').models |
  Where-Object name -eq 'qwen3.5:9b' | Select-Object name,digest
$warmup = @{
    model='qwen3.5:9b'
    prompt='Reply only with OK.'
    stream=$false
    think=$false
    keep_alive='15m'
    options=@{temperature=0; seed=42; num_ctx=4096}
} | ConvertTo-Json
Invoke-RestMethod 'http://127.0.0.1:11434/api/generate' -Method Post -ContentType 'application/json' -Body $warmup
ollama ps
& $eduPython -B scripts/p2_demo.py --mode live 1> (Join-Path $demoEvidence 'demo-live.json')
if ($LASTEXITCODE -ne 0) { throw 'Live demo stopped. Preserve the terminal evidence.' }
$demo = Get-Content -Raw (Join-Path $demoEvidence 'demo-live.json') | ConvertFrom-Json
```

The proposal prompts and usage appear on stderr, and the completed JSON transcript is stdout. Use a terminal with interactive stdin. The pinned provider and model can still vary on the development examples. Record any observation that differs from the runbook. The four evaluation runs have separate frozen evidence. The recording uses the development scenarios above.

For standalone entrypoint help, use `python -m eduflow.cli --help`. To run the HTTP service directly, create an exclusive scratch store and set the model configuration first. API docs are served at `http://127.0.0.1:8000/docs`. The automated driver provisions its own authenticated request and trigger samples.

The full-mode service uses separate credentials for reviewer, operator and event source. Generate disposable synthetic credentials in the shell that launches the service. Keep their values out of the transcript and recording.

```powershell
$env:EDUFLOW_REVIEWER_ID = 'demo-teacher'
$env:EDUFLOW_OPERATOR_ID = 'demo-operator'
$env:EDUFLOW_EVENT_SOURCE_ID = 'demo-source'
$env:EDUFLOW_REVIEWER_TOKEN = & $eduPython -B -c "import secrets; print(secrets.token_urlsafe(24))"
$env:EDUFLOW_OPERATOR_TOKEN = & $eduPython -B -c "import secrets; print(secrets.token_urlsafe(24))"
$env:EDUFLOW_EVENT_SOURCE_TOKEN = & $eduPython -B -c "import secrets; print(secrets.token_urlsafe(24))"
```

Run the service command below as a PowerShell background job or in a child shell that inherits these environment variables. Use one server process per business database. The automated walkthrough above configures its own synthetic fixtures and retrieval index.

```powershell
$env:EDUFLOW_BUSINESS_DB = Join-Path $demoEvidence 'manual-api.sqlite'
$env:EDUFLOW_CHECKPOINT_DB = Join-Path $demoEvidence 'manual-api-checkpoint.sqlite'
$env:EDUFLOW_MODEL = 'qwen3.5:9b'
$env:EDUFLOW_OLLAMA_URL = 'http://127.0.0.1:11434'
$env:EDUFLOW_MODEL_TIMEOUT_SECONDS = '30'
$env:EDUFLOW_RETRIEVAL_MANIFEST = (Resolve-Path 'data/synthetic/d5/manifest.json').Path
$env:EDUFLOW_RETRIEVAL_INDEX = Join-Path $demoEvidence 'manual-dev-index.npz'
@'
import os
from pathlib import Path

from eduflow.retrieval.bge import BgeSmallEnEmbedder
from eduflow.retrieval.index import IndexSettings, build_index

embedder = BgeSmallEnEmbedder()
build_index(
    manifest_path=Path(os.environ["EDUFLOW_RETRIEVAL_MANIFEST"]),
    index_path=Path(os.environ["EDUFLOW_RETRIEVAL_INDEX"]),
    embedder=embedder,
    settings=IndexSettings(max_tokens=embedder.max_tokens),
)
'@ | & $eduPython -B -
if ($LASTEXITCODE -ne 0) { throw 'Development retrieval index build failed' }
& $eduPython -B -m uvicorn eduflow.api.api:app --host 127.0.0.1 --port 8000
```

From the credential-configured client shell, use the operator token for the QA request.

```powershell
$operatorHeaders = @{ Authorization = "Bearer $env:EDUFLOW_OPERATOR_TOKEN" }
$chatBody = @{ message = 'What tuition refund applies if I withdraw six calendar days before the first scheduled session?' } | ConvertTo-Json -Compress
Invoke-RestMethod 'http://127.0.0.1:8000/chat' -Method Post -Headers $operatorHeaders -ContentType 'application/json' -Body $chatBody
```

Use the development retrieval index and corpus for the cited result in the recording. The automated walkthrough prepares them and verifies both the cited answer and the abstention.

Stop the manual service when finished. If operating the CLI manually, give it a different `EDUFLOW_BUSINESS_DB` and `EDUFLOW_CHECKPOINT_DB` for concurrent use.

## Manual interface and audit reference

Use the following request shapes in the authorized recording session, with the same synthetic seed and retrieval setup as the walkthrough. The offline walkthrough already exercises these paths.

| Operation | Authority | Expected response |
| --- | --- | --- |
| `POST /chat` with `{"message":"..."}` | Operator `Authorization: Bearer <token>` | Full mode schedules RAG Q&A through `AsyncOrchestrator` and waits. Success is 200 with `result` and `usage`. A valid request with missing or invalid operator credentials is 403. Invalid bodies return a sanitized 422. |
| `POST /requests?wait=true`, `GET /tasks/{task_id}` | Operator Bearer | 200 for waiting results and task inspection. Without the wait query, dispatch returns 202 and clarification returns 200. |
| `POST /triggers/assignment-submissions`, `POST /triggers/academic-risk`, `GET /triggers/events/{event_id}` | `X-EduFlow-Event-Token: <token>` | Intake 202 and event lookup 200. Use the intake task ID with an operator for task inspection. |
| `GET /approvals/{approval_id}`, `POST /approvals/{approval_id}/decision`, `POST /actions/{action_id}/execute` | Reviewer Bearer | Review the proposal before decision. Pending execution is 409. Valid approval permits one effect, and replay returns its existing receipt. |

Runtime defaults are **60 s Worker / 30 s model call / 15 s shutdown grace**. At most **3** Workers are active and **32** requests are queued. Saturated admissions return HTTP **503** with `error.code = QUEUE_FULL`, and create no overflow task. Correlate event, request, task and approval IDs with the task inspection audit and execution receipt. Approval stays fail-closed on pending, rejected or stale proposals.

Use the CLI after stopping the manual server, or assign distinct business and checkpoint SQLite files. Start from the same synthetic fixture seed when comparing results. A direct lesson request requires the lesson details in addition to the text.

```powershell
$env:EDUFLOW_BUSINESS_DB = Join-Path $demoEvidence 'manual-cli.sqlite'
$env:EDUFLOW_CHECKPOINT_DB = Join-Path $demoEvidence 'manual-cli-checkpoint.sqlite'
$env:EDUFLOW_CLI_OPERATOR_TOKEN = $env:EDUFLOW_OPERATOR_TOKEN
$env:EDUFLOW_CLI_REVIEWER_TOKEN = $env:EDUFLOW_REVIEWER_TOKEN
$env:EDUFLOW_CLI_EVENT_SOURCE_TOKEN = $env:EDUFLOW_EVENT_SOURCE_TOKEN
$request = @{
    idempotency_key = 'manual-lesson-1'
    text = 'Prepare a beginner lesson on equivalent fractions for fictional algebra students.'
    lesson_request = @{
        operation = 'PREPARE'
        course_id = 'ALG101'
        audience = 'Fictional algebra students'
        learning_level = 'beginner'
        duration_minutes = 20
        context_version = 'dev-v1'
        objectives = @('Explain equivalent fractions and check one example')
        context = @{'dev-note' = 'Scaling numerator and denominator equally preserves the value.'}
    }
} | ConvertTo-Json -Depth 8 -Compress
$request | & $eduPython -B -m eduflow.cli request submit
```

The standalone CLI waits for terminal results. Passing `--no-wait` returns `CLI_WAIT_REQUIRED` before admission because the standalone application shuts down at command exit. Use `task status <task_id>` with the same CLI store to inspect the result and audit.

## Reproduce the deterministic gate results

The first four commands run fully offline from the locked environment. Retrieval-only loads the cached BGE runtime described above. It performs no Ollama calls. Keep raw outputs outside the repository.

```powershell
$evalEvidence = Join-Path $env:TEMP ('eduflow-p2-evals-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $evalEvidence | Out-Null
& $eduPython -B evals/p2_trigger_eval.py --output (Join-Path $evalEvidence 'trigger.json')
& $eduPython -B evals/d9_gate_a7.py --output (Join-Path $evalEvidence 'approval-a7.json')
& $eduPython -B evals/p2_reliability_eval.py --output (Join-Path $evalEvidence 'reliability.json')
& $eduPython -B evals/p2_concurrency_benchmark.py --output (Join-Path $evalEvidence 'concurrency.json')
& $eduPython -B evals/p2_rag_eval.py --mode retrieval-only --output (Join-Path $evalEvidence 'retrieval.json')
foreach ($name in 'trigger','reliability','concurrency','retrieval') {
    $row = Get-Content -Raw (Join-Path $evalEvidence "$name.json") | ConvertFrom-Json
    $row | Select-Object gate,status,metrics | ConvertTo-Json -Depth 10
}
(Get-Content -Raw (Join-Path $evalEvidence 'approval-a7.json') | ConvertFrom-Json).scores |
  ConvertTo-Json -Depth 10
```

Read the archived live scores and separate semantic/source-support packets from the [acceptance report](../evals/P2_ACCEPTANCE_REPORT.md#four-run-longitudinal-scorecard). Attach the demo recording and evidence only after verifying the published revision and replacing local workspace paths with reviewer-accessible links.
