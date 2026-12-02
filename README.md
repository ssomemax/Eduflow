# EduFlow

EduFlow is a lightweight AI agent orchestration system for training institutions. It uses scoped synthetic context, a bounded asyncio scheduler, SQLite audit records, and human approval for sensitive effects.

The project exposes **FastAPI** and a **local CLI**. A natural-language router dispatches requests to three Workers.

| Worker | Responsibility |
| --- | --- |
| RAG Q&A | Answer from versioned local sources, use allowlisted read-only tools and abstain when evidence is insufficient. |
| Assignment Grading & Feedback | Produce a criterion-level draft against the supplied rubric and submission evidence. |
| Lesson Preparation | Prepare lessons and evidence-scoped support plans from direct requests or academic-risk events. |

Two Triggers cover assignment submissions and academic risk from repeated unexcused absence or declining grades. A single scheduler owner per database allows 3 active Workers and 32 waiting requests. The runtime defaults are 60 s per Worker, 30 s per model call and 15 s for shutdown grace. Full-mode `POST /chat` requires operator authorization and runs through the scheduler. Reviewer, operator and event-source credentials are distinct. A reviewer must approve a proposed grade change or message before execution. Deliveries are simulated as local SQLite records. [Architecture](docs/architecture.md) · [Contracts](docs/contracts.md) · [Workflows](docs/workflows.md)

## Install and test

Use Python 3.12, `uv` and Git. The commands below use Windows PowerShell from the repository root. Use LF line endings when cloning so frozen fixture bytes match.

```powershell
git clone --config core.autocrlf=false https://github.com/ssomemax/Eduflow.git
Set-Location Eduflow
uv sync --frozen --python 3.12
$eduPython = (Resolve-Path .venv/Scripts/python.exe).Path
& $eduPython -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
```

Run the Windows tests with loopback access enabled. The offline walkthrough needs the locked development environment and Git. It uses its own disposable SQLite stores and deterministic model responses.

```powershell
& $eduPython -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function tests/test_p2_demo.py
& $eduPython -B scripts/p2_demo.py --mode deterministic
& $eduPython -B -m eduflow.cli --help
```

The [demo runbook](docs/DEMO_RUNBOOK.md) describes the FastAPI and CLI walkthrough, the optional local Ollama recording, and reproduction commands for the four deterministic gates and retrieval-only benchmark. The optional dense retrieval runtime and weights are documented there. The [evaluation specification](docs/evaluation.md) defines scoring and the [acceptance specification](docs/acceptance.md) defines release evidence.

## P2 status

Engineering freeze `27cb020b5c4456998df7d636228bce7e86b0eee3`. Run 4 passed **6/8 domains**. Triggers, approval, reliability, concurrency, RAG and routing passed. Grading and Lesson Prep failed their live `qwen3.5:9b` quality gates. The live audit found zero unauthorized grade writes, deliveries or execution receipts across 41 SQLite stores. Developer review, the GitHub release SHA and the recording remain pending. [Acceptance report](evals/P2_ACCEPTANCE_REPORT.md) · [Demo runbook](docs/DEMO_RUNBOOK.md)
