"""Run retrieval experiments E1 (chunking) and E2 (retrieval method) on the golden set.

Reads:   data/gold/retrieval_v1/questions.jsonl and qrels.parquet (see deallens-golden)
         data/index/passages.duckdb (see deallens-index)
Writes:  data/eval/retrieval/<experiment>/<run>/
             per_question.parquet   every question's scores under every variant
             summary.md, summary.json  means with 95% bootstrap intervals, and paired
                                    differences from the first (baseline) variant

E1 compares chunking strategies with the same search (hybrid). Bigger passages contain the
answer more often, so E1 also reports tokens@5: how much text the top 5 results hand to an LLM.
E2 compares search methods on the `section` passages, with and without a cross-encoder
reranking the top 50 hybrid candidates. E2-ctx is an ablation: with the company/year filter on,
it reranks with and without each passage's context line.

Every variant is compared with the first (baseline) variant. A variant that adds one step to
another (`compare_with`) is also compared with that one, so each step's own effect is tested.

Usage:
    deallens-eval-retrieval e1
    deallens-eval-retrieval e2 --limit 20     # a quick look on the first 20 questions
    deallens-eval-retrieval e2-ctx            # reranker context-line ablation
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import numpy as np

from deallens.config import Settings
from deallens.evaluation import build_golden, metrics
from deallens.retrieval.build_index import index_path, passages_table
from deallens.retrieval.encoder import DEFAULT_MODEL, MODELS, TextEncoder, Vectors, load_encoder
from deallens.retrieval.rerank import (
    DEFAULT_RERANKER,
    RERANK_DEPTH,
    RERANKERS,
    Reranker,
    load_reranker,
    rerank,
)
from deallens.retrieval.search import Filters, Mode, Retriever

K = 10
PARENT_DEPTH = 50  # passages searched to pick the top K parents


@dataclass(frozen=True)
class Variant:
    name: str
    strategy: str
    mode: Mode
    filter_company_year: bool = False  # restrict to the company and year the question names
    parent_doc: bool = False  # return each hit's parent passage (up to 2,048 tokens) instead
    rerank: bool = False  # reorder the top RERANK_DEPTH candidates with a cross-encoder
    rerank_context: bool = True  # give the reranker each passage's context line too
    compare_with: str | None = None  # the variant this one adds a step to


EXPERIMENTS: dict[str, list[Variant]] = {
    "e1": [
        Variant("fixed_512", "fixed_512", "hybrid"),
        Variant("fixed_1024", "fixed_1024", "hybrid"),
        Variant("section", "section", "hybrid"),
        Variant("section + parent", "section", "hybrid", parent_doc=True, compare_with="section"),
    ],
    "e2": [
        Variant("bm25", "section", "bm25"),
        Variant("dense", "section", "dense"),
        Variant("hybrid", "section", "hybrid"),
        Variant("hybrid + company/year filter", "section", "hybrid", filter_company_year=True),
        Variant("hybrid + rerank", "section", "hybrid", rerank=True, compare_with="hybrid"),
        Variant(
            "hybrid + company/year filter + rerank",
            "section",
            "hybrid",
            filter_company_year=True,
            rerank=True,
            compare_with="hybrid + company/year filter",
        ),
    ],
    # Ablation: with the company/year filter, does the context line mislead the reranker?
    "e2-ctx": [
        Variant("hybrid + company/year filter", "section", "hybrid", filter_company_year=True),
        Variant(
            "filter + rerank",
            "section",
            "hybrid",
            filter_company_year=True,
            rerank=True,
        ),
        Variant(
            "filter + rerank, passage text only",
            "section",
            "hybrid",
            filter_company_year=True,
            rerank=True,
            rerank_context=False,
            compare_with="filter + rerank",
        ),
    ],
}
# (column, label, whether to show a bootstrap interval)
METRICS = [
    ("hit_at_1", "Hit@1", True),
    ("hit_at_5", "Hit@5", True),
    ("hit_at_10", "Hit@10", True),
    ("hit_at_10_lenient", "Hit@10 (lenient)", True),
    ("recall_at_10", "Recall@10", True),
    ("mrr_at_10", "MRR@10", True),
    ("ndcg_at_10", "nDCG@10", True),
    ("tokens_at_5", "Tokens@5", False),
]
COMPARED = ("mrr_at_10", "ndcg_at_10")  # paired differences between variants


class _CachedEncoder:
    """Encodes each question once, however many variants search with it."""

    def __init__(self, inner: TextEncoder) -> None:
        self.inner = inner
        self.name, self.dim, self.max_tokens = inner.name, inner.dim, inner.max_tokens
        self._queries: dict[str, Vectors] = {}

    def encode_documents(self, texts: Sequence[str]) -> Vectors:
        return self.inner.encode_documents(texts)

    def encode_query(self, text: str) -> Vectors:
        if text not in self._queries:
            self._queries[text] = self.inner.encode_query(text)
        return self._queries[text]

    def count_tokens(self, texts: Sequence[str]) -> list[int]:
        return self.inner.count_tokens(texts)


def _units(
    con: duckdb.DuckDBPyConnection, variant: Variant, chunk_ids: list[str]
) -> tuple[dict[str, str], dict[str, int]]:
    """Map passages to what a variant returns (itself, or its parent), and each unit's tokens."""
    if not chunk_ids:
        return {}, {}
    table = passages_table(variant.strategy)
    if not variant.parent_doc:
        rows = con.execute(
            f"SELECT chunk_id, n_tokens FROM {table} WHERE list_contains(?, chunk_id)",
            [chunk_ids],
        ).fetchall()
        return {c: c for c, _ in rows}, {c: n for c, n in rows}
    rows = con.execute(
        f"SELECT chunk_id, parent_id FROM {table} WHERE list_contains(?, chunk_id)", [chunk_ids]
    ).fetchall()
    parent_of = {c: p for c, p in rows}
    tokens = con.execute(
        f"SELECT parent_id, sum(n_tokens)::INTEGER FROM {table} "
        "WHERE list_contains(?, parent_id) GROUP BY parent_id",
        [sorted(set(parent_of.values()))],
    ).fetchall()
    return parent_of, {p: n for p, n in tokens}


def score_question(
    con: duckdb.DuckDBPyConnection,
    retriever: Retriever,
    variant: Variant,
    question: dict[str, Any],
    relevant: dict[str, int],
    k: int = K,
    reranker: Reranker | None = None,
) -> dict[str, Any]:
    """Search for one question and score the ranking against its graded passages."""
    filters = (
        Filters(ciks=(question["cik"],), fiscal_years=(question["fiscal_year"],))
        if variant.filter_company_year
        else Filters()
    )
    start = time.perf_counter()
    depth = PARENT_DEPTH if variant.parent_doc else k
    if variant.rerank:
        if reranker is None:
            raise ValueError(f"variant {variant.name!r} needs a reranker")
        candidates = retriever.search(
            question["question"], variant.mode, max(depth, RERANK_DEPTH), filters
        )
        hits = rerank(reranker, question["question"], candidates, depth, variant.rerank_context)
    else:
        hits = retriever.search(question["question"], variant.mode, depth, filters)
    latency_ms = (time.perf_counter() - start) * 1000

    retrieved = [h.chunk_id for h in hits]
    unit_of, tokens = _units(con, variant, retrieved + list(relevant))
    ranking: list[str] = []
    for chunk_id in retrieved:  # parents in order of their best passage, each once
        unit = unit_of[chunk_id]
        if unit not in ranking:
            ranking.append(unit)
    ranking = ranking[:k]
    unit_grades: dict[str, int] = {}
    for chunk_id, grade in relevant.items():
        unit = unit_of.get(chunk_id, chunk_id)
        unit_grades[unit] = max(unit_grades.get(unit, 0), grade)

    grades = [unit_grades.get(unit, 0) for unit in ranking]
    n_strict = sum(g >= 2 for g in unit_grades.values())
    return {
        "question_id": question["question_id"],
        "variant": variant.name,
        "item": question["item"],
        "hit_at_1": metrics.hit_at_k(grades, 1),
        "hit_at_5": metrics.hit_at_k(grades, 5),
        "hit_at_10": metrics.hit_at_k(grades, 10),
        "hit_at_10_lenient": metrics.hit_at_k(grades, 10, min_grade=1),
        "recall_at_10": metrics.recall_at_k(grades, n_strict, 10),
        "mrr_at_10": metrics.reciprocal_rank(grades, 10),
        "ndcg_at_10": metrics.ndcg_at_k(grades, list(unit_grades.values()), 10),
        "tokens_at_5": sum(tokens.get(unit, 0) for unit in ranking[:5]),
        "latency_ms": latency_ms,
        "ranking": ranking,
    }


def run(
    data_dir: Path,
    experiment: str,
    encoder: TextEncoder | None,
    limit: int | None = None,
    k: int = K,
    reranker: Reranker | None = None,
) -> Path:
    """Score every variant of an experiment. Returns the folder the results were written to."""
    gold = build_golden.output_dir(data_dir)
    questions_path, qrels_path = gold / "questions.jsonl", gold / "qrels.parquet"
    if not qrels_path.is_file():
        raise FileNotFoundError(f"{qrels_path} does not exist: run `deallens-golden label` first")
    questions = [
        json.loads(line) for line in questions_path.read_text(encoding="utf-8").splitlines()
    ][:limit]
    relevant: dict[tuple[str, str], dict[str, int]] = {}
    for qid, strategy, chunk_id, grade in duckdb.execute(
        "SELECT question_id, strategy, chunk_id, grade FROM read_parquet(?)",
        [qrels_path.as_posix()],
    ).fetchall():
        relevant.setdefault((qid, strategy), {})[chunk_id] = grade

    path = index_path(data_dir)
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist: run `deallens-index` first")
    con = duckdb.connect(path.as_posix(), read_only=True)
    cached = _CachedEncoder(encoder) if encoder else None
    variants = EXPERIMENTS[experiment]
    retrievers = {v.strategy: Retriever(con, v.strategy, cached) for v in variants}
    rows = []
    for variant in variants:
        for question in questions:
            rows.append(
                score_question(
                    con,
                    retrievers[variant.strategy],
                    variant,
                    question,
                    relevant.get((question["question_id"], variant.strategy), {}),
                    k,
                    reranker,
                )
            )
        print(f"{variant.name}: {len(questions)} questions scored", flush=True)
    index_info = con.execute("SELECT * FROM index_info").fetchall()
    con.close()
    return _write(
        data_dir, experiment, variants, rows, len(questions), encoder, reranker, index_info
    )


def _write(
    data_dir: Path,
    experiment: str,
    variants: list[Variant],
    rows: list[dict[str, Any]],
    n_questions: int,
    encoder: TextEncoder | None,
    reranker: Reranker | None,
    index_info: list[Any],
) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = data_dir / "eval" / "retrieval" / experiment / stamp
    target.mkdir(parents=True, exist_ok=True)
    with duckdb.connect() as con:
        con.execute(
            "CREATE TABLE scores (question_id VARCHAR, variant VARCHAR, item VARCHAR, "
            + ", ".join(f"{column} DOUBLE" for column, _, _ in METRICS)
            + ", latency_ms DOUBLE, ranking VARCHAR[])"
        )
        columns = ["question_id", "variant", "item", *(c for c, _, _ in METRICS)]
        columns += ["latency_ms", "ranking"]
        con.executemany(
            f"INSERT INTO scores VALUES ({', '.join('?' * len(columns))})",
            [[row[c] for c in columns] for row in rows],
        )
        path = (target / "per_question.parquet").as_posix()
        con.execute(f"COPY scores TO '{path}' (FORMAT parquet)")

    by_variant = {v.name: [r for r in rows if r["variant"] == v.name] for v in variants}
    baseline = variants[0].name
    summary: dict[str, Any] = {
        "experiment": experiment,
        "run": stamp,
        "questions": n_questions,
        "variants": [v.__dict__ for v in variants],
        "embedding_model": encoder.name if encoder else None,
        "reranker": (
            {"name": reranker.name, "revision": RERANKERS[reranker.name].revision}
            if reranker and reranker.name in RERANKERS
            else (reranker.name if reranker else None)
        ),
        "rerank_depth": RERANK_DEPTH if any(v.rerank for v in variants) else None,
        "index": [list(map(str, row)) for row in index_info],
        "git_commit": _git_commit(),
        "results": {},
    }
    references = {
        v.name: [r for r in (baseline, v.compare_with) if r and r != v.name] for v in variants
    }
    for name, scored in by_variant.items():
        result: dict[str, Any] = {}
        for column, _, _ in METRICS:
            mean, low, high = metrics.bootstrap_ci([r[column] for r in scored])
            result[column] = {"mean": mean, "ci95": [low, high]}
        latencies = [r["latency_ms"] for r in scored]
        result["latency_ms"] = {
            "p50": float(np.percentile(latencies, 50)) if latencies else None,
            "p95": float(np.percentile(latencies, 95)) if latencies else None,
        }
        for reference in references[name]:
            for column in COMPARED:
                diff, low, high = metrics.paired_difference_ci(
                    [r[column] for r in scored], [r[column] for r in by_variant[reference]]
                )
                result[f"{column}_vs_{reference}"] = {"mean": diff, "ci95": [low, high]}
        summary["results"][name] = result
    (target / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (target / "summary.md").write_text(_markdown(summary, references), encoding="utf-8")
    print(_markdown(summary, references))
    return target


def _markdown(summary: dict[str, Any], references: dict[str, list[str]]) -> str:
    header = ["Variant", *(label for _, label, _ in METRICS), "p50 ms"]
    lines = [
        f"# {summary['experiment'].upper()}: {summary['questions']} questions, run "
        f"{summary['run']}",
        "",
        "Means with 95% bootstrap intervals. Strict scores count only the filing the question "
        "names.",
        "",
        "| " + " | ".join(header) + " |",
        "|" + "---|" * len(header),
    ]
    for name, result in summary["results"].items():
        cells = [name]
        for column, _, interval in METRICS:
            mean, (low, high) = result[column]["mean"], result[column]["ci95"]
            cells.append(f"{mean:.3f} [{low:.3f}, {high:.3f}]" if interval else f"{mean:,.0f}")
        p50 = result["latency_ms"]["p50"]
        cells.append(f"{p50:.0f}" if p50 is not None else "")
        lines.append("| " + " | ".join(cells) + " |")
    lines += ["", "Paired differences (95% bootstrap interval):", ""]
    for name, result in summary["results"].items():
        for reference in references[name]:
            for column in COMPARED:
                mean, (low, high) = (
                    result[f"{column}_vs_{reference}"]["mean"],
                    result[f"{column}_vs_{reference}"]["ci95"],
                )
                verdict = "" if low <= 0 <= high else " (interval excludes 0)"
                lines.append(
                    f"- {name} vs {reference}, {column}: "
                    f"{mean:+.3f} [{low:+.3f}, {high:+.3f}]{verdict}"
                )
    return "\n".join(lines) + "\n"


def _git_commit() -> str | None:
    """The commit the code ran at, marked -dirty if there were uncommitted changes."""
    try:
        head, status = (
            subprocess.run(
                ["git", *args], capture_output=True, text=True, check=True, timeout=10
            ).stdout.strip()
            for args in (["rev-parse", "HEAD"], ["status", "--porcelain", "--", "src"])
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return f"{head}-dirty" if status else head or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="deallens-eval-retrieval", description=__doc__.split("\n")[0]
    )
    parser.add_argument("experiment", choices=sorted(EXPERIMENTS))
    parser.add_argument("--model", choices=sorted(MODELS), default=DEFAULT_MODEL)
    parser.add_argument("--reranker", choices=sorted(RERANKERS), default=DEFAULT_RERANKER)
    parser.add_argument("--limit", type=int, help="score only the first N questions")
    args = parser.parse_args(argv)
    variants = EXPERIMENTS[args.experiment]
    try:
        encoder = load_encoder(args.model) if any(v.mode != "bm25" for v in variants) else None
        reranker = load_reranker(args.reranker) if any(v.rerank for v in variants) else None
        run(
            Settings.from_env().data_dir,
            args.experiment,
            encoder,
            args.limit,
            reranker=reranker,
        )
    except (FileNotFoundError, duckdb.CatalogException) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
