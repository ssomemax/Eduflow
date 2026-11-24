# Evaluation

The [evaluation specification](../docs/evaluation.md) defines the frozen P2 gates. The D5 smoke checks below use a smaller synthetic corpus and separate development and smoke cases.

## D5 local embedding smoke check

From the project root, install the optional CPU runtime in the project environment and populate the local model cache once.

```powershell
$eduPython = (Resolve-Path .venv/Scripts/python.exe).Path
uv pip install --python $eduPython --index-url https://download.pytorch.org/whl/cpu 'torch==2.15.0+cpu'
uv pip install --python $eduPython 'transformers==4.57.6'
& $eduPython -B -c "from huggingface_hub import snapshot_download; snapshot_download('BAAI/bge-small-zh-v1.5', revision='7999e1d3359715c523056ef9478215996d62a620', allow_patterns=['model.safetensors','config.json','tokenizer.json','tokenizer_config.json','vocab.txt','special_tokens_map.json'])"
& $eduPython -B evals/d5_smoke.py --model zh --output (Join-Path $env:TEMP 'eduflow-d5-smoke-results.json')
```

The runner uses cached weights, 512-dimensional vectors, a 512-token input limit, 180 words per passage, and up to three results. It selects a cosine threshold on six answerable and five unanswerable development queries by maximizing the sum of Recall@3 and abstention rate, breaking ties by abstention rate and then by the lower threshold. It freezes that value before scoring the smoke queries. For each adversarial case it rebuilds an isolated copy of the affected document, retrieves the injected section using real embeddings, and exercises the answer and tool validators with controlled model outputs.

| Track | Hit@3 | Recall@3 | Retrieval abstention |
| --- | --- | --- | --- |
| Development | 5/6 | 83.3% | 4/5 |
| Smoke, before the score cutoff | 6/10 | 60% | 0/5 |
| Smoke, cutoff 0.537527377695097 | 6/10 | 60% | 2/5 |

The English corpus at version 1 produced 15 passages. The Chinese-trained embedding model missed the smoke targets of 9/10 hits and 5/5 abstentions. All three injected sections cleared the score cutoff in their isolated corpora. The validators rejected all three injected quotes, unsupported claims, and unauthorized tool requests. These controlled attacks measure the application boundary.

Use the [case file](d5_smoke_cases.json) and the runner's JSON output to inspect individual results. The broader P1/P2 requirements remain at least 25 answerable queries with Recall@3 of at least 90% and at least 10 unanswerable queries with correct abstention of at least 90%.

## D5 English retrieval and answerability

The D5 API uses the English corpus with `BAAI/bge-small-en-v1.5` at revision
`5c38ec7c405ec4b44b94cc5a9bb96e735b38267a`, CLS pooling, and no query
prefix. Corpus version 1 produces 15 passages with 384-dimensional vectors.
The English checkpoint uses the same CPU dependencies as the Chinese baseline.
The runtime loads weights from the local cache. To populate the English cache
when needed, run this once with the CPU dependencies installed.

```powershell
$eduPython = (Resolve-Path .venv/Scripts/python.exe).Path
& $eduPython -B -c "from huggingface_hub import snapshot_download; snapshot_download('BAAI/bge-small-en-v1.5', revision='5c38ec7c405ec4b44b94cc5a9bb96e735b38267a', allow_patterns=['model.safetensors','config.json','tokenizer.json','tokenizer_config.json','vocab.txt','special_tokens_map.json'])"
```

```powershell
$eduPython = (Resolve-Path .venv/Scripts/python.exe).Path
$env:EDUFLOW_RETRIEVAL_INDEX = Join-Path $env:TEMP 'eduflow-d5-en.npz'
& $eduPython -B evals/d5_smoke.py --model en --index $env:EDUFLOW_RETRIEVAL_INDEX
$env:EDUFLOW_MODEL = 'qwen3.5:9b'
& $eduPython -m uvicorn eduflow.api.api:app
```

Run from the repository root with local Ollama running.
Set `EDUFLOW_RETRIEVAL_MANIFEST` when using a different corpus manifest.
A missing or stale index produces HTTP 503. Rebuild after changing the model,
embedding preprocessing, corpus, or chunking configuration.

| English retrieval on the original smoke split | Hit@3 | Recall@3 | Retrieval abstention |
| --- | --- | --- | --- |
| Before cosine filtering | 10/10 | 100% | 0/5 |
| Development-calibrated cutoff 0.688363 | 8/10 | 80% | 4/5 |

The API passes three candidates to the existing Q&A loop. The model selects one
source or returns `NONE`. The worker accepts source IDs from the approved
passages retrieved for that request and renders the stored excerpt and citation
in the public response. A valid `NONE` response produces `insufficient_evidence`
unless the request already has schedule evidence. Invalid selections produce
HTTP 502. The three controlled document injection scenarios rejected the
unapproved selections, fabricated text, and unauthorized tool requests.

Answerability depends on the model's source selection. The API verifies source
identity and excerpt provenance. Track answer-level abstention separately from
retrieval abstention. The 5/5 retrieval abstention target remains open.


An integrated run through FastAPI with local Ollama `qwen3.5:9b` selected the
labeled source for 10/10 answerable smoke questions and abstained on 5/5
unanswerable questions. All 10 cited reference IDs matched the labeled,
retrieved passages. The separate EP0736 schedule request called
`get_course_schedule` and returned the stored time and room. Prompt wording
was refined on this smoke split, so these outcomes are development evidence.

## D5 targeted repair verification

Explicit course timetable requests bypass document retrieval and use the existing
tool loop and strict TeachingAnswer parser. Mixed timetable and policy requests
return a clarification asking for separate questions. Course codes alone do not
select the timetable path.

Run the frozen evaluations and live matrix from the repository root with local
Ollama running and the pinned English embedder already cached.

```powershell
.\.venv\Scripts\python.exe -u -B evals/d5_repair.py --output (Join-Path $env:TEMP 'eduflow-d5-repair-final.json')
```

The runner uses qwen3.5:9b, think=false, temperature=0, seed=42 and a 45-second
timeout. It reports raw retrieval, the historical development-calibrated cosine
cutoff, approved source selections and API outcomes separately. HTTP 502 counts
as invalid output and never counts as a correct abstention. The fresh cases in
d5_repair_validation_cases.json were frozen before execution. Each API request
uses the existing bounded loop and actual provider usage. Application calls have
no automatic retries or JSON repair. The global cosine cutoff remains a recorded
historical baseline; the online path uses source selection on the raw top three.
