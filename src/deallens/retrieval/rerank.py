"""Rerank search results with a cross-encoder: the second stage of retrieval.

A cross-encoder reads the question and one passage together and scores how well the passage
answers it. That is more accurate than comparing two separately made vectors, but too slow
to run over every passage, so it only reorders the top candidates of a first-stage search
(BM25, dense or hybrid).

Search code depends only on the `Reranker` protocol, so tests use a small fake and other
rerankers can be added beside the open one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

import numpy as np

from deallens.retrieval.encoder import document_text
from deallens.retrieval.search import Filters, Hit

RERANK_DEPTH = 50  # first-stage candidates the cross-encoder reorders


@dataclass(frozen=True)
class RerankerSpec:
    name: str
    hf_id: str
    revision: str  # a pinned commit, so a rerun scores with exactly the same weights
    max_tokens: int  # question and passage together; anything past this is not read
    licence: str


RERANKERS = {
    spec.name: spec
    for spec in [
        RerankerSpec(
            name="bge-reranker-base",
            hf_id="BAAI/bge-reranker-base",
            revision="2cfc18c9415c912f9d8155881c133215df768a70",
            max_tokens=512,
            licence="MIT",
        ),
    ]
}
DEFAULT_RERANKER = "bge-reranker-base"


class Reranker(Protocol):
    name: str

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        """One relevance score per text, higher is better. Only the order matters."""
        ...


class CrossEncoderReranker:
    """An open cross-encoder, run locally with sentence-transformers."""

    def __init__(self, spec: RerankerSpec, device: str | None = None, batch_size: int = 16) -> None:
        # Imported here so the rest of the package (and CI) does not need torch.
        import torch
        from sentence_transformers import CrossEncoder

        self.spec, self.name, self.batch_size = spec, spec.name, batch_size
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self._model: Any = CrossEncoder(
            spec.hf_id, revision=spec.revision, device=self.device, max_length=spec.max_tokens
        )

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        scores = self._model.predict([(query, text) for text in texts], batch_size=self.batch_size)
        return [float(s) for s in np.asarray(scores, dtype=np.float32).reshape(len(texts))]


def load_reranker(name: str = DEFAULT_RERANKER, device: str | None = None) -> Reranker:
    if name not in RERANKERS:
        raise ValueError(f"unknown reranker {name!r}; known: {', '.join(RERANKERS)}")
    return CrossEncoderReranker(RERANKERS[name], device)


def worth_reranking(filters: Filters) -> bool:
    """Whether reranking is expected to improve a search with these filters.

    Not when the filters fix one company and one fiscal year, so every candidate comes from
    one filing: there `bge-reranker-base` orders passages worse than hybrid search does
    (E2, golden set v1: MRR@10 0.783 without it, 0.691 with it, 0.632 without the context
    line), at about ten times the latency. Fusing its ranking with hybrid's did not earn its
    cost either. Without such filters it helps a lot (MRR@10 0.407 -> 0.740).
    """
    return not (len(filters.ciks) == 1 and len(filters.fiscal_years) == 1)


def rerank(
    reranker: Reranker, query: str, hits: Sequence[Hit], k: int, with_context: bool = True
) -> list[Hit]:
    """Reorder first-stage hits by the reranker's score and return the top k.

    By default each passage is scored with its context line (company, fiscal year, Item), as
    it was embedded: questions name a company and year, and the passage text alone often does
    not. `with_context=False` scores the passage text alone; it was tried for one-filing
    searches (experiment e2-ctx) and did worse, so it is kept only to reproduce that ablation.
    A hit keeps its first-stage ranks and gains `first_stage`, its rank before reranking.
    Ties keep the first-stage order.
    """
    texts = [document_text(h.context, h.text) if with_context else h.text for h in hits]
    scores = reranker.score(query, texts)
    order = sorted(range(len(hits)), key=lambda i: (-scores[i], hits[i].rank))
    return [
        replace(
            hits[i],
            rank=rank,
            score=scores[i],
            ranks={**hits[i].ranks, "first_stage": hits[i].rank},
        )
        for rank, i in enumerate(order[:k], 1)
    ]
