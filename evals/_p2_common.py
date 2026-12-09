"""Shared freeze verification, runtime metadata, and reporting helpers for P2 eval runners."""

from collections.abc import Sequence
from datetime import UTC, datetime
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_P2_FREEZE = ROOT / "evals" / "p2_freeze.json"
DEFAULT_P2_V2_FREEZE = ROOT / "evals" / "p2_v2_freeze.json"
DEFAULT_P2_V3_FREEZE = ROOT / "evals" / "p2_v3_freeze.json"
P2_V3_FILES = ("grading_cases.json",)


def resolve_p2_suite(suite: str, filename: str) -> tuple[str, Path]:
    """Return (case_rel_path, freeze_manifest_path) for 'p2_v1', 'p2_v2' or the grading-only 'p2_v3'."""
    if suite == "p2_v1":
        return f"data/synthetic/p2/{filename}", DEFAULT_P2_FREEZE
    if suite == "p2_v2":
        return f"data/synthetic/p2_v2/{filename}", DEFAULT_P2_V2_FREEZE
    if suite == "p2_v3":
        if filename not in P2_V3_FILES:
            raise ValueError(f"Suite p2_v3 only provides {', '.join(P2_V3_FILES)}, not {filename}")
        return f"data/synthetic/p2_v3/{filename}", DEFAULT_P2_V3_FREEZE
    raise ValueError(f"Unsupported P2 suite: {suite}")


def sha256_lf(path: Path) -> str:
    """Compute SHA-256 over LF-normalized UTF-8 file bytes."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def verify_p2_freeze(
    required_files: Sequence[str] | None = None,
    *,
    freeze_path: Path | None = None,
    root: Path = ROOT,
) -> dict:
    """Verify frozen P2 manifest SHA-256 digests and fail closed on any mismatch."""
    manifest_file = freeze_path or DEFAULT_P2_FREEZE
    if not manifest_file.is_file():
        raise ValueError(f"Missing P2 freeze manifest: {manifest_file}")
    freeze = json.loads(manifest_file.read_text(encoding="utf-8"))
    entries = freeze.get("files")
    if not isinstance(entries, dict) or not entries:
        raise ValueError("Invalid P2 freeze manifest: missing files mapping")
    for req in required_files or ():
        if req not in entries:
            raise ValueError(f"Required frozen file missing from manifest: {req}")
    checked = 0
    for rel, expected in entries.items():
        target = root / rel
        if not target.is_file():
            raise ValueError(f"Frozen P2 file does not exist: {rel}")
        actual = sha256_lf(target)
        if actual != expected:
            raise ValueError(
                f"Frozen P2 SHA-256 mismatch for {rel}: expected {expected}, got {actual}"
            )
        checked += 1
    return {
        "manifest": str(manifest_file.relative_to(root)).replace("\\", "/")
        if manifest_file.is_relative_to(root)
        else str(manifest_file),
        "manifest_sha256": sha256_lf(manifest_file),
        "version": freeze.get("version"),
        "baseline_commit": freeze.get("baseline_commit"),
        "verified_files": checked,
        "files": dict(entries),
    }


def _pkg_version(name: str) -> str | None:
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def runtime_metadata(repo_root: Path = ROOT) -> dict:
    """Collect commit SHA, Python/SQLite/OS details, and locked package versions."""
    try:
        git_commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, text=True
        ).strip()
    except (OSError, subprocess.SubprocessError):
        git_commit = None
    return {
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "git_commit": git_commit,
        "python_version": sys.version.split()[0],
        "platform": platform.platform(),
        "os": platform.system(),
        "cpu_count": os.cpu_count(),
        "sqlite_version": sqlite3.sqlite_version,
        "packages": {
            pkg: _pkg_version(pkg)
            for pkg in ("pydantic", "fastapi", "langgraph", "httpx", "numpy")
        },
    }


def default_output_path(name: str) -> Path:
    """Return an untracked temp path so eval runs never dirty the Git repository."""
    return Path(tempfile.gettempdir()) / f"eduflow-p2-{name}-results.json"


def write_report(
    payload: dict,
    output_path: Path,
    *,
    markdown_path: Path | None = None,
    markdown_text: str | None = None,
) -> None:
    """Write machine-readable JSON (and optional Markdown summary) with LF line endings."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, indent=2, ensure_ascii=True) + "\n"
    output_path.write_bytes(rendered.replace("\r\n", "\n").encode("utf-8"))
    if markdown_path is not None and markdown_text is not None:
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        md_norm = (markdown_text.rstrip("\r\n") + "\n").replace("\r\n", "\n")
        markdown_path.write_bytes(md_norm.encode("utf-8"))
