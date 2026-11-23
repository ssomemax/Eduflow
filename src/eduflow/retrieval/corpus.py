"""Versioned Markdown documents and deterministic source spans."""

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

MAX_PASSAGE_WORDS = 180
HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+([^\r\n]+)(?:\r?\n|\Z)", re.MULTILINE)
PARAGRAPH_BREAK = re.compile(r"\r?\n(?:[ \t]*\r?\n)+")
SENTENCE_END = re.compile(r"[.!?](?=\s|$)\s*|[。！？]\s*")
IDENTITY_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class Document:
    document_id: str
    title: str
    version: str
    source_path: str
    content: str
    approved_sections: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Chunk:
    document_id: str
    document_version: str
    chunk_id: str
    source_path: str
    section: str
    start: int
    end: int
    text: str
    approved_evidence: bool = False


def load_corpus(manifest_path: Path) -> list[Document]:
    """Load UTF-8 documents whose paths are relative to the manifest."""
    root = manifest_path.resolve().parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    documents = []
    seen_ids: set[str] = set()
    for entry in manifest["documents"]:
        doc_id = entry["document_id"]
        version = entry["version"]
        title = entry["title"]
        if not all(
            isinstance(value, str) and IDENTITY_PART.fullmatch(value)
            for value in (doc_id, version)
        ):
            raise ValueError("Invalid document ID or version")
        if doc_id in seen_ids:
            raise ValueError(f"Duplicate document ID: {doc_id}")
        source = Path(entry["source_path"])
        resolved = (root / source).resolve()
        if source.is_absolute() or not resolved.is_relative_to(root):
            raise ValueError("Source path must stay inside the corpus directory")
        # Byte decoding preserves CRLF for exact text and offsets.
        content = resolved.read_bytes().decode("utf-8")
        if not isinstance(title, str) or not title.strip() or not content.strip():
            raise ValueError(f"Document must have a title and content: {doc_id}")
        approvals = entry.get("approved_sections", {})
        if not isinstance(approvals, dict) or any(
            not name.strip() or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for name, digest in approvals.items()
        ):
            raise ValueError(f"Invalid approved sections: {doc_id}")
        documents.append(Document(doc_id, title, version, source.as_posix(), content, approvals))
        seen_ids.add(doc_id)
    return documents


def _sections(document: Document) -> Iterator[tuple[str, int, int]]:
    start = 0
    section = document.title
    for heading in HEADING.finditer(document.content):
        if document.content[start:heading.start()].strip():
            yield section, start, heading.start()
        section = heading.group(1).strip()
        start = heading.end()
    if document.content[start:].strip():
        yield section, start, len(document.content)


def section_digest(text: str) -> str:
    """Hash section body text, independent of Git's line ending conversion."""
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _split_paragraph(text: str, fits: Callable[[str], bool]) -> Iterator[int]:
    """Yield split offsets, preferring sentence ends and then whitespace."""
    start = 0
    while not fits(text[start:]):
        remainder = text[start:]
        sentence_ends = [match.end() for match in SENTENCE_END.finditer(remainder)]
        word_breaks = [match.end() for match in re.finditer(r"\s+", remainder)]
        for boundaries in (sentence_ends, word_breaks, range(1, len(remainder))):
            end = next(
                (offset for offset in reversed(boundaries) if fits(remainder[:offset])), 0
            )
            if end:
                break
        if not end:
            raise ValueError("Chunk budget cannot fit the next source character")
        start += end
        yield start
    yield len(text)


def _chunk_spans(text: str, fits: Callable[[str], bool]) -> Iterator[tuple[int, int]]:
    start = previous_end = 0
    paragraph_ends = [match.end() for match in PARAGRAPH_BREAK.finditer(text)]
    if not paragraph_ends or paragraph_ends[-1] != len(text):
        paragraph_ends.append(len(text))
    for end in paragraph_ends:
        if fits(text[start:end]):
            previous_end = end
            continue
        if start < previous_end:
            yield start, previous_end
        paragraph = text[previous_end:end]
        start = previous_end
        if not fits(paragraph):
            for offset in _split_paragraph(paragraph, fits):
                yield start, previous_end + offset
                start = previous_end + offset
        previous_end = end
    if start < previous_end:
        yield start, previous_end


def chunk_document(
    document: Document,
    *,
    max_words: int = MAX_PASSAGE_WORDS,
    count_tokens: Callable[[str], int] | None = None,
    max_tokens: int | None = None,
) -> list[Chunk]:
    """Chunk exact text. An embedding token counter must include special tokens."""
    if (count_tokens is None) != (max_tokens is None):
        raise ValueError("Set count_tokens and max_tokens together")
    if max_words < 1 or (max_tokens is not None and max_tokens < 1):
        raise ValueError("Chunk limits must be positive")

    def fits(text: str) -> bool:
        if len(text.split()) > max_words:
            return False
        if count_tokens is None or max_tokens is None:
            return True
        return count_tokens(text) <= max_tokens

    chunks = []
    for section, base, end in _sections(document):
        section_text = document.content[base:end]
        approved = document.approved_sections.get(section) == section_digest(section_text)
        for start, stop in _chunk_spans(section_text, fits):
            chunks.append(Chunk(
                document.document_id,
                document.version,
                f"{document.document_id}@{document.version}/p{len(chunks) + 1:03d}",
                document.source_path,
                section,
                base + start,
                base + stop,
                section_text[start:stop],
                approved_evidence=approved,
            ))
    return chunks
