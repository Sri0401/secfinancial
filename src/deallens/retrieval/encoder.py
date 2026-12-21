"""Text encoders: turn passages and questions into embedding vectors.

Search code depends only on the `TextEncoder` protocol, so tests use a small fake and other
models (Vertex `text-embedding-005`, for experiment E1/E2) can be added beside the open one.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
import numpy.typing as npt

Vectors = npt.NDArray[np.float32]


@dataclass(frozen=True)
class ModelSpec:
    name: str  # used in data paths and table names
    hf_id: str
    revision: str  # a pinned commit, so a rebuild embeds with exactly the same weights
    dim: int
    max_tokens: int
    query_prefix: str  # what the model's authors say to put before a search query
    licence: str


MODELS = {
    spec.name: spec
    for spec in [
        ModelSpec(
            name="bge-small-en-v1.5",
            hf_id="BAAI/bge-small-en-v1.5",
            revision="5c38ec7c405ec4b44b94cc5a9bb96e735b38267a",
            dim=384,
            max_tokens=512,
            query_prefix="Represent this sentence for searching relevant passages: ",
            licence="MIT",
        ),
    ]
}
DEFAULT_MODEL = "bge-small-en-v1.5"


def document_text(context: str, text: str) -> str:
    """What is embedded for a passage: the line saying where it is from, then the passage."""
    return f"{context}\n\n{text}"


class TextEncoder(Protocol):
    name: str
    dim: int
    max_tokens: int

    def encode_documents(self, texts: Sequence[str]) -> Vectors:
        """One unit-length row per text."""
        ...

    def encode_query(self, text: str) -> Vectors:
        """A unit-length vector for one search question."""
        ...

    def count_tokens(self, texts: Sequence[str]) -> list[int]:
        """The model's own token counts, before it cuts anything off."""
        ...


class SentenceTransformerEncoder:
    """An open embedding model, run locally with sentence-transformers."""

    def __init__(self, spec: ModelSpec, device: str | None = None, batch_size: int = 32) -> None:
        # Imported here so the rest of the package (and CI) does not need torch.
        import torch
        from sentence_transformers import SentenceTransformer

        self.spec = spec
        self.name, self.dim, self.max_tokens = spec.name, spec.dim, spec.max_tokens
        self.batch_size = batch_size
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        # float32 on purpose: on GTX 16xx cards float16 ran 4x slower, not faster.
        self._model: Any = SentenceTransformer(
            spec.hf_id, revision=spec.revision, device=self.device
        )
        self._model.max_seq_length = spec.max_tokens

    def encode_documents(self, texts: Sequence[str]) -> Vectors:
        vectors = self._model.encode(
            list(texts), batch_size=self.batch_size, normalize_embeddings=True
        )
        return np.asarray(vectors, dtype=np.float32).reshape(len(texts), self.dim)

    def encode_query(self, text: str) -> Vectors:
        vector = self._model.encode(self.spec.query_prefix + text, normalize_embeddings=True)
        return np.asarray(vector, dtype=np.float32)

    def count_tokens(self, texts: Sequence[str]) -> list[int]:
        # Counting past the limit is the point here; the tokenizer would warn that it is.
        logger = logging.getLogger("transformers.tokenization_utils_base")
        level = logger.level
        logger.setLevel(logging.ERROR)
        try:
            ids = self._model.tokenizer(list(texts), add_special_tokens=True)["input_ids"]
        finally:
            logger.setLevel(level)
        return [len(row) for row in ids]


def load_encoder(name: str = DEFAULT_MODEL, device: str | None = None) -> TextEncoder:
    if name not in MODELS:
        raise ValueError(f"unknown model {name!r}; known: {', '.join(MODELS)}")
    return SentenceTransformerEncoder(MODELS[name], device)
