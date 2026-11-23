"""Offline CPU adapter for the pinned D5 embedding model."""

from collections.abc import Sequence

from .index import RetrievalError

MODEL_ID = "BAAI/bge-small-zh-v1.5"
MODEL_REVISION = "7999e1d3359715c523056ef9478215996d62a620"
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


class BgeSmallZhEmbedder:
    weights_revision = MODEL_REVISION
    query_prefix = QUERY_PREFIX
    model_id = MODEL_ID
    revision = f"{MODEL_REVISION}+cls-zh-query-prefix-v1"

    def __init__(self) -> None:
        import torch
        from transformers import AutoModel, AutoTokenizer

        self._torch = torch
        options = {"revision": self.weights_revision, "local_files_only": True}
        try:
            self._tokenizer = AutoTokenizer.from_pretrained(self.model_id, **options)
            self._model = AutoModel.from_pretrained(
                self.model_id, use_safetensors=True, **options
            ).eval()
        except (OSError, ValueError) as exc:
            raise RetrievalError("Cannot load the pinned local BGE model") from exc
        self.max_tokens = min(
            self._tokenizer.model_max_length, self._model.config.max_position_embeddings
        )

    def count_passage_tokens(self, text: str) -> int:
        return len(self._tokenizer.encode(text, add_special_tokens=True, truncation=False))

    def _encode(self, texts: Sequence[str]) -> list[list[float]]:
        batch = self._tokenizer(
            list(texts), padding=True, truncation=False, return_tensors="pt"
        )
        if batch["input_ids"].shape[1] > self.max_tokens:
            raise RetrievalError("Embedding input exceeds the model token limit")
        with self._torch.inference_mode():
            return self._model(**batch).last_hidden_state[:, 0, :].tolist()

    def embed_passages(self, passages: Sequence[str]) -> list[list[float]]:
        return self._encode(passages)

    def embed_query(self, query: str) -> list[float]:
        return self._encode([self.query_prefix + query])[0]


class BgeSmallEnEmbedder(BgeSmallZhEmbedder):
    model_id = "BAAI/bge-small-en-v1.5"
    weights_revision = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
    revision = f"{weights_revision}+cls-no-query-prefix-v1"
    query_prefix = ""
