"""Rebuildable local cosine index for the synthetic document corpus."""

import hashlib
import json
import math
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol
from zipfile import BadZipFile

import numpy as np

from .corpus import MAX_PASSAGE_WORDS, Chunk, Document, chunk_document, load_corpus

INDEX_SCHEMA_VERSION = 2
MAX_RESULTS = 3


class RetrievalError(RuntimeError):
    """The corpus, index, or embedder cannot be used for retrieval."""


class Embedder(Protocol):
    """The revision identifies weights, tokenizer, and embedding preprocessing."""

    model_id: str
    revision: str

    def count_passage_tokens(self, text: str) -> int: ...
    def embed_passages(self, passages: Sequence[str]) -> Sequence[Sequence[float]]: ...
    def embed_query(self, query: str) -> Sequence[float]: ...


@dataclass(frozen=True)
class IndexSettings:
    max_tokens: int
    max_words: int = MAX_PASSAGE_WORDS

    def __post_init__(self) -> None:
        if self.max_tokens < 1 or self.max_words < 1:
            raise ValueError("Chunk limits must be positive")


@dataclass(frozen=True)
class RetrievalHit:
    document_id: str
    document_version: str
    chunk_id: str
    source_path: str
    excerpt: str
    similarity_score: float
    approved_evidence: bool = False


def _corpus_snapshot(
    manifest_path: Path, embedder: Embedder, settings: IndexSettings
) -> tuple[list[Document], dict[str, object]]:
    try:
        documents = sorted(load_corpus(manifest_path), key=lambda doc: doc.document_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RetrievalError("Cannot load the retrieval corpus") from exc
    if not documents:
        raise RetrievalError("The retrieval corpus is empty")
    if not embedder.model_id.strip() or not embedder.revision.strip():
        raise RetrievalError("The embedding model ID and revision are required")
    serialized = json.dumps([asdict(doc) for doc in documents], sort_keys=True)
    return documents, {
        "schema_version": INDEX_SCHEMA_VERSION,
        "model_id": embedder.model_id,
        "model_revision": embedder.revision,
        "corpus_fingerprint": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
        "chunking": asdict(settings),
    }


def _normalize(rows: object, expected_rows: int) -> np.ndarray:
    try:
        matrix = np.asarray(rows, dtype=np.float64)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RetrievalError("Embedding vectors must be numeric") from exc
    if (
        matrix.ndim != 2
        or matrix.shape[0] != expected_rows
        or not matrix.shape[1]
        or not np.isfinite(matrix).all()
    ):
        raise RetrievalError("Invalid embedding dimensions or values")
    scale = np.max(np.abs(matrix), axis=1, keepdims=True)
    if np.any(scale == 0):
        raise RetrievalError("Embedding vectors must be nonzero")
    scaled = matrix / scale
    return scaled / np.linalg.norm(scaled, axis=1, keepdims=True)


def build_index(
    *,
    manifest_path: Path,
    index_path: Path,
    embedder: Embedder,
    settings: IndexSettings,
) -> int:
    """Build the archive and return its passage count."""
    documents, signature = _corpus_snapshot(manifest_path, embedder, settings)
    chunks = [
        chunk
        for doc in documents
        for chunk in chunk_document(
            doc,
            count_tokens=embedder.count_passage_tokens,
            max_tokens=settings.max_tokens,
            max_words=settings.max_words,
        )
    ]
    if not chunks:
        raise RetrievalError("The corpus has no passages to index")

    vectors = _normalize(embedder.embed_passages([chunk.text for chunk in chunks]), len(chunks))
    metadata = json.dumps({"signature": signature, "chunks": [asdict(chunk) for chunk in chunks]})

    # Keeping both parts in one file lets an interrupted rebuild preserve the old index.
    index_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=index_path.parent) as directory:
        temporary_path = Path(directory) / "index.npz"
        np.savez(temporary_path, vectors=vectors, metadata=metadata)
        temporary_path.replace(index_path)
    return len(chunks)


def _load_index(
    index_path: Path, signature: dict[str, object]
) -> tuple[list[Chunk], np.ndarray]:
    try:
        with index_path.open("rb") as source:
            archive = np.load(source, allow_pickle=False)
            if isinstance(archive, np.ndarray):
                raise ValueError("Expected a NumPy archive")
            with archive:
                metadata = json.loads(archive["metadata"].item())
                if metadata["signature"] != signature:
                    raise RetrievalError("Retrieval index is stale. Rebuild it before searching.")
                chunks = [Chunk(**row) for row in metadata["chunks"]]
                vectors = archive["vectors"]
        if (
            not chunks
            or vectors.dtype != np.float64
            or vectors.ndim != 2
            or vectors.shape[0] != len(chunks)
            or not vectors.shape[1]
            or not np.isfinite(vectors).all()
            or not np.allclose(np.linalg.norm(vectors, axis=1), 1)
        ):
            raise ValueError("Invalid index vectors")
    except FileNotFoundError as exc:
        raise RetrievalError("Retrieval index is missing. Build it before searching.") from exc
    except (OSError, ValueError, TypeError, KeyError, EOFError, BadZipFile) as exc:
        raise RetrievalError("Retrieval index is unreadable. Rebuild it before searching.") from exc
    return chunks, vectors


def retrieve_documents(
    query: str,
    top_k: int = MAX_RESULTS,
    *,
    manifest_path: Path,
    index_path: Path,
    embedder: Embedder,
    settings: IndexSettings,
    min_similarity: float,
) -> list[RetrievalHit]:
    """Return up to three passages satisfying the configured relevance threshold."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Query must be nonblank")
    if type(top_k) is not int or not 1 <= top_k <= MAX_RESULTS:
        raise ValueError("top_k must be an integer from 1 to 3")
    if not math.isfinite(min_similarity) or not -1 <= min_similarity <= 1:
        raise ValueError("Minimum similarity must be between -1 and 1")

    _, signature = _corpus_snapshot(manifest_path, embedder, settings)
    chunks, vectors = _load_index(index_path, signature)
    query_vector = _normalize([embedder.embed_query(query.strip())], 1)[0]
    if vectors.shape[1] != query_vector.size:
        raise RetrievalError("Query and index embedding dimensions differ")
    scores = np.clip(vectors @ query_vector, -1.0, 1.0)
    candidates = [
        (chunk, float(score))
        for chunk, score in zip(chunks, scores, strict=True)
        if score >= min_similarity
    ]
    ranked = sorted(candidates, key=lambda hit: (
        -hit[1], hit[0].document_id, hit[0].document_version, hit[0].chunk_id,
    ))
    return [
        RetrievalHit(
            chunk.document_id, chunk.document_version, chunk.chunk_id,
            chunk.source_path, chunk.text, score, chunk.approved_evidence,
        )
        for chunk, score in ranked[:top_k]
    ]
