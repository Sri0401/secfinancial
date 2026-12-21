"""Test stand-ins shared by several test modules: a fake encoder and reranker, and a tiny
passage data set."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import duckdb
import numpy as np

from deallens.processing import build_chunks
from deallens.retrieval.encoder import Vectors


class FakeEncoder:
    """Hashes each word into one of 64 dimensions: texts sharing words have similar vectors."""

    name, dim, max_tokens = "fake-model", 64, 512

    def __init__(self) -> None:
        self.documents_encoded = 0
        self.queries_encoded = 0

    def _vector(self, text: str) -> Vectors:
        vector = np.zeros(self.dim, dtype=np.float32)
        for word in re.findall(r"[a-z]+", text.lower()):
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dim] += 1.0
        norm = np.linalg.norm(vector)
        return vector / norm if norm else vector

    def encode_documents(self, texts: Sequence[str]) -> Vectors:
        self.documents_encoded += len(texts)
        return np.stack([self._vector(t) for t in texts]).astype(np.float32)

    def encode_query(self, text: str) -> Vectors:
        self.queries_encoded += 1
        return self._vector(text)

    def count_tokens(self, texts: Sequence[str]) -> list[int]:
        return [len(t.split()) + 2 for t in texts]


class FakeReranker:
    """Scores a text by how many of the question's distinct words it contains."""

    name = "fake-reranker"

    def __init__(self) -> None:
        self.pairs_scored = 0
        self.texts_seen: list[str] = []

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        self.pairs_scored += len(texts)
        self.texts_seen.extend(texts)
        words = set(re.findall(r"[a-z]+", query.lower()))
        return [float(len(words & set(re.findall(r"[a-z]+", t.lower())))) for t in texts]


# (cik, company, sector, year, item, text, repeat_share)
PASSAGES = [
    (1, "Acme Corp", "software", 2022, "1A", "One customer makes most of our revenue.", None),
    (1, "Acme Corp", "software", 2023, "1A", "One customer makes most of our revenue.", 1.0),
    (1, "Acme Corp", "software", 2023, "7A", "Rising interest rates raise borrowing cost.", 0.1),
    (2, "Bolt Inc", "machinery", 2023, "1A", "Steel shortages disrupt our supply chain.", 0.0),
    (2, "Bolt Inc", "machinery", 2023, "1", "We build industrial pumps and valves.", 0.2),
    (2, "Bolt Inc", "machinery", 2023, "7", "Revenue grew on strong pump demand.", 0.3),
]  # fmt: skip


def write_chunks(
    data_dir: Path,
    passages: Sequence[tuple[Any, ...]] = PASSAGES,
    parents: dict[int, int] | None = None,
) -> None:
    """Write `passages` as every strategy's chunks. `parents` maps a passage's position to the
    position whose parent it shares (by default each passage is its own parent)."""
    for strategy in build_chunks.STRATEGIES:
        by_cik: dict[int, list[list[Any]]] = {}
        for i, (cik, company, sector, year, item, text, repeat) in enumerate(passages):
            chunk_id = f"acc-{cik}-{year}:{item}:{strategy}:{i}"
            parent_id = f"acc-{cik}-{year}:{item}:{strategy}:p{(parents or {}).get(i, i)}"
            context = f"{company}, FY{year} 10-K, Item {item}"
            url = f"https://www.sec.gov/{cik}/{year}.htm"
            row = [chunk_id, f"acc-{cik}-{year}", cik, company, sector, year, item, i, ""]
            row += [context, text, len(text.split()), parent_id, repeat, url]
            by_cik.setdefault(cik, []).append(row)
        for cik, rows in by_cik.items():
            path = build_chunks.output_dir(data_dir) / f"strategy={strategy}" / f"cik={cik}.parquet"
            build_chunks._write(rows, path)


class ScriptedModel:
    """A language model that gives the replies it was handed, in order, and records its calls."""

    name = "scripted"

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []  # (system, user)

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((system, user))
        return self.replies.pop(0)


def write_warehouse(data_dir: Path) -> None:
    """Write a dbt warehouse holding the two companies of PASSAGES."""
    path = data_dir / "warehouse" / "deallens.duckdb"
    path.parent.mkdir(parents=True)
    ratios = ", ".join(
        f"0.25::DOUBLE AS {name}"
        for name in (
            "revenue_growth_yoy", "revenue_cagr_3y", "gross_margin", "operating_margin",
            "ebitda_margin", "fcf_margin", "net_debt_to_ebitda",
        )
    )  # fmt: skip
    amounts = ", ".join(
        f"1000000::DECIMAL(38, 4) AS {name}"
        for name in ("ebitda", "net_income", "free_cash_flow", "total_debt", "net_debt")
    )
    with duckdb.connect(path.as_posix()) as con:
        con.execute(f"""
            CREATE SCHEMA marts;
            CREATE TABLE marts.dim_company AS
                SELECT * FROM (VALUES (1, 'Acme Corp', 'software', 2022, 2023),
                                      (2, 'Bolt Inc', 'machinery', 2023, 2023))
                t(cik, company_name, sector_key, first_fiscal_year, last_fiscal_year);
            CREATE TABLE marts.metric_annual AS
                SELECT t.*, {amounts}, {ratios}
                FROM (VALUES (1, 'Acme Corp', 'software', 2022, 100000000::DECIMAL(38, 4)),
                             (1, 'Acme Corp', 'software', 2023, 125000000),
                             (2, 'Bolt Inc', 'machinery', 2023, 80000000))
                t(cik, company_name, sector_key, fiscal_year, revenue);
            CREATE TABLE marts.screening_universe AS SELECT cik FROM marts.dim_company;
            CREATE TABLE marts.screening_filings AS SELECT cik FROM marts.dim_company;
            CREATE TABLE marts.fct_financial_facts AS SELECT cik FROM marts.dim_company;
        """)
