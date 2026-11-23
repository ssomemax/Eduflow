from pathlib import Path

import pytest

from eduflow.retrieval.corpus import Document, chunk_document, load_corpus


CORPUS = Path(__file__).resolve().parents[1] / "data/synthetic/d5/manifest.json"


def test_corpus_rebuild_preserves_versioned_sources():
    documents = load_corpus(CORPUS)
    assert {doc.document_id for doc in documents} == {
        "assignment-guidelines", "attendance-policy", "course-assessment-rules",
        "java-oop-notes", "refund-policy",
    }
    for doc in documents:
        chunks = chunk_document(doc)
        assert len(chunks) == 3
        assert all(chunk.approved_evidence for chunk in chunks)
        assert all(chunk.text.strip().endswith(".") for chunk in chunks)
        assert all(chunk.section for chunk in chunks)
        assert [chunk.chunk_id for chunk in chunks] == [
            f"{doc.document_id}@{doc.version}/p{number:03d}"
            for number in range(1, 4)
        ]
        for chunk in chunks:
            assert chunk.text == doc.content[chunk.start:chunk.end]
            assert chunk.source_path == doc.source_path
    assert [chunk_document(doc) for doc in load_corpus(CORPUS)] == [
        chunk_document(doc) for doc in documents
    ]


def test_chunking_prefers_paragraphs_and_sentences_without_losing_text():
    body = "\r\nOne short paragraph.\r\n\r\nKeep this sentence. Split after this. Last words.\r\n"
    doc = Document("test", "Example", "1", "example.md", "# Example\r\n## Test\r\n" + body)
    chunks = chunk_document(doc, max_words=6)
    assert [chunk.text.strip() for chunk in chunks] == [
        "One short paragraph.", "Keep this sentence. Split after this.", "Last words.",
    ]
    assert "".join(chunk.text for chunk in chunks) == body


def test_token_budget_applies_to_text_without_spaces():
    doc = Document("test", "Example", "1", "example.md", "甲乙丙。丁戊己。庚辛壬癸子。")
    chunks = chunk_document(doc, count_tokens=len, max_tokens=4)
    assert [chunk.text for chunk in chunks][:2] == ["甲乙丙。", "丁戊己。"]
    assert all(len(chunk.text) <= 4 for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks) == doc.content
    with pytest.raises(ValueError, match="together"):
        chunk_document(doc, max_tokens=4)

