"""Serve a deterministic local workspace with synthetic assignment evidence."""

import argparse
import json
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import patch

import uvicorn

from p2_demo import OLLAMA, database_env, model_transport, seed_demo_assignment
from eduflow.api.api import app
from eduflow.api.workspace import AssignmentExample, WorkspaceCatalog


DEMO_ROLES = {
    "EDUFLOW_OPERATOR_ID": "workspace-demo-operator",
    "EDUFLOW_OPERATOR_TOKEN": "demo-operator",
    "EDUFLOW_REVIEWER_ID": "workspace-demo-reviewer",
    "EDUFLOW_REVIEWER_TOKEN": "demo-reviewer",
    "EDUFLOW_EVENT_SOURCE_ID": "workspace-demo-event-source",
    "EDUFLOW_EVENT_SOURCE_TOKEN": "demo-event-source",
}


def load_examples(directory: Path) -> list[AssignmentExample]:
    bundle = json.loads((directory / "scenarios.json").read_text(encoding="utf-8"))
    examples = {case["id"]: case for case in bundle["cases"]}
    ordered = (examples["assignment-current"], examples["assignment-superseded"])
    return [AssignmentExample(label=case["label"], body=case["body"]) for case in ordered]


def load_catalog(directory: Path) -> WorkspaceCatalog:
    catalog = json.loads((directory / "catalog.json").read_text(encoding="utf-8"))
    return WorkspaceCatalog(
        courses={item["course_id"]: item["title"] for item in catalog["courses"]},
        learners={item["student_id"]: item["display_name"] for item in catalog["learners"]},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="Optional extracted synthetic demo pack")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="eduflow-workspace-demo-") as directory:
        db = Path(directory) / "demo.sqlite"
        if args.data_dir:
            copyfile(args.data_dir / "demo.sqlite", db)
            examples = load_examples(args.data_dir)
            catalog = load_catalog(args.data_dir)
        else:
            example = seed_demo_assignment(db)
            examples = [AssignmentExample(label="Equivalent fractions assignment", body=example)]
            catalog = WorkspaceCatalog(courses={"ALG101": "Equivalent fractions"}, learners={"demo-learner": "Demo Learner"})
        environment = {
            **database_env(db), **DEMO_ROLES, "EDUFLOW_MODEL_PROVIDER": "ollama",
            "EDUFLOW_MODEL": "offline-workspace-fixture", "EDUFLOW_OLLAMA_URL": OLLAMA,
            "EDUFLOW_RETRIEVAL_INDEX": "",
        }
        app.state.workspace_assignment_examples = examples
        app.state.workspace_catalog = catalog
        print(f"Open http://127.0.0.1:{args.port}/workspace", flush=True)
        print("Event source: demo-event-source · Operator: demo-operator · Reviewer: demo-reviewer", flush=True)
        with patch.dict(os.environ, environment), model_transport("deterministic"):
            uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()

