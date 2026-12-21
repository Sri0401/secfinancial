"""Metric and experiment-runner tests, on a tiny index searched with a fake encoder."""

from __future__ import annotations

import json
import math
from pathlib import Path

import duckdb
import pytest
from fakes import PASSAGES, FakeEncoder, FakeReranker, write_chunks

from deallens.evaluation import build_golden, metrics, run_retrieval
from deallens.retrieval import build_embeddings, build_index


def test_hit_recall_and_reciprocal_rank() -> None:
    assert metrics.hit_at_k([0, 0, 2], 2) == 0.0
    assert metrics.hit_at_k([0, 0, 2], 3) == 1.0
    assert metrics.hit_at_k([0, 1], 2) == 0.0  # grade 1 is not strictly relevant
    assert metrics.hit_at_k([0, 1], 2, min_grade=1) == 1.0
    assert metrics.recall_at_k([2, 0, 2], n_relevant=3, k=2) == pytest.approx(1 / 3)
    assert metrics.recall_at_k([0], n_relevant=0, k=1) == 0.0
    assert metrics.reciprocal_rank([0, 1, 2], k=10) == pytest.approx(1 / 3)
    assert metrics.reciprocal_rank([0, 1, 2], k=10, min_grade=1) == pytest.approx(1 / 2)
    assert metrics.reciprocal_rank([0, 0, 2], k=2) == 0.0


def test_ndcg_uses_graded_gains_and_the_ideal_order() -> None:
    # gain 2^2 - 1 = 3 at rank 2 (discount log2(3)) against the ideal 3 at rank 1
    assert metrics.ndcg_at_k([0, 2], [2], 10) == pytest.approx(1 / math.log2(3))
    assert metrics.ndcg_at_k([2, 1], [2, 1], 10) == pytest.approx(1.0)
    assert metrics.ndcg_at_k([1, 2], [2, 1], 10) < 1.0
    assert metrics.ndcg_at_k([0, 0], [], 10) == 0.0


def test_bootstrap_intervals() -> None:
    assert metrics.bootstrap_ci([1.0, 1.0, 1.0]) == (1.0, 1.0, 1.0)
    assert all(math.isnan(x) for x in metrics.bootstrap_ci([]))
    mean, low, high = metrics.bootstrap_ci([0.0, 1.0] * 50)
    assert mean == 0.5 and 0.35 < low < 0.5 < high < 0.65
    diff, low, high = metrics.paired_difference_ci([1, 0, 1, 1] * 10, [0, 0, 1, 0] * 10)
    assert diff == pytest.approx(0.5) and low > 0
    with pytest.raises(ValueError, match="same questions"):
        metrics.paired_difference_ci([1, 0], [1])


# Bolt's Item 1 has two passages under one parent, for E1's parent-document variant.
EXTRA = (2, "Bolt Inc", "machinery", 2023, "1", "Bolt sells valves to water utilities.", 0.0)
QUESTIONS = [
    {
        "question_id": "rq-steel",
        "question": "In its FY2023 10-K, does Bolt report steel shortages in its supply chain?",
        "evidence_quote": "Steel shortages disrupt our supply chain.",
        "cik": 2,
        "fiscal_year": 2023,
        "item": "1A",
    },
    {
        "question_id": "rq-customer",
        "question": "In FY2023, how much revenue does Acme get from one customer?",
        "evidence_quote": "One customer makes most of our revenue.",
        "cik": 1,
        "fiscal_year": 2023,
        "item": "1A",
    },
    {
        "question_id": "rq-valves",
        "question": "Who buys Bolt's valves according to its FY2023 10-K?",
        "evidence_quote": "Bolt sells valves to water utilities.",
        "cik": 2,
        "fiscal_year": 2023,
        "item": "1",
    },
]


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    data_dir = tmp_path_factory.mktemp("data")
    write_chunks(data_dir, [*PASSAGES, EXTRA], parents={6: 4})
    build_embeddings.build(data_dir, FakeEncoder())
    build_index.build(data_dir)
    gold = build_golden.output_dir(data_dir)
    gold.mkdir(parents=True)
    (gold / "questions.jsonl").write_text("".join(json.dumps(q) + "\n" for q in QUESTIONS))
    build_golden.label(data_dir)
    return data_dir


def summary(target: Path) -> dict[str, dict[str, dict[str, float]]]:
    results: dict[str, dict[str, dict[str, float]]] = json.loads(
        (target / "summary.json").read_text()
    )["results"]
    return results


def test_e2_scores_every_variant_on_every_question(data_dir: Path) -> None:
    encoder, reranker = FakeEncoder(), FakeReranker()
    target = run_retrieval.run(data_dir, "e2", encoder, reranker=reranker)
    results = summary(target)
    assert list(results) == [v.name for v in run_retrieval.EXPERIMENTS["e2"]]
    assert results["bm25"]["hit_at_10"]["mean"] == 1.0
    assert "mrr_at_10_vs_bm25" in results["dense"]
    assert encoder.queries_encoded == len(QUESTIONS)  # once per question, not per variant
    rows = duckdb.execute(
        "SELECT variant, question_id, ranking FROM read_parquet(?)",
        [(target / "per_question.parquet").as_posix()],
    ).fetchall()
    assert len(rows) == len(QUESTIONS) * len(run_retrieval.EXPERIMENTS["e2"])
    assert reranker.pairs_scored > 0
    asked = {q["question_id"]: f"acc-{q['cik']}-{q['fiscal_year']}:" for q in QUESTIONS}
    for variant, qid, ranking in rows:
        if "filter" in variant:
            assert ranking and all(unit.startswith(asked[qid]) for unit in ranking)
    assert "| bm25 |" in (target / "summary.md").read_text()


def test_a_step_is_also_compared_with_the_variant_it_adds_to(data_dir: Path) -> None:
    target = run_retrieval.run(data_dir, "e2", FakeEncoder(), reranker=FakeReranker())
    results = summary(target)
    assert set(results["hybrid + rerank"]) >= {"mrr_at_10_vs_bm25", "mrr_at_10_vs_hybrid"}
    filtered = results["hybrid + company/year filter + rerank"]
    assert "ndcg_at_10_vs_hybrid + company/year filter" in filtered
    assert "mrr_at_10_vs_hybrid" not in results["hybrid"]  # not compared with itself
    text = (target / "summary.md").read_text()
    assert "- hybrid + rerank vs hybrid, mrr_at_10:" in text
    assert json.loads((target / "summary.json").read_text())["reranker"] == "fake-reranker"


def test_context_ablation_compares_passage_only_with_full_rerank(data_dir: Path) -> None:
    reranker = FakeReranker()
    target = run_retrieval.run(data_dir, "e2-ctx", FakeEncoder(), reranker=reranker)
    results = summary(target)
    assert list(results) == [v.name for v in run_retrieval.EXPERIMENTS["e2-ctx"]]
    assert "mrr_at_10_vs_filter + rerank" in results["filter + rerank, passage text only"]
    with_context = [t for t in reranker.texts_seen if t.startswith(("Acme Corp", "Bolt Inc"))]
    assert 0 < len(with_context) < len(reranker.texts_seen)  # one variant each way


def test_rerank_variant_needs_a_reranker(data_dir: Path) -> None:
    with pytest.raises(ValueError, match="needs a reranker"):
        run_retrieval.run(data_dir, "e2", FakeEncoder())


def test_e1_parent_variant_returns_parents_with_their_tokens(data_dir: Path) -> None:
    target = run_retrieval.run(data_dir, "e1", FakeEncoder())
    rows = duckdb.execute(
        "SELECT variant, question_id, ranking, tokens_at_5, hit_at_10 FROM read_parquet(?)",
        [(target / "per_question.parquet").as_posix()],
    ).fetchall()
    by = {(variant, qid): (ranking, tokens, hit) for variant, qid, ranking, tokens, hit in rows}
    ranking, tokens, hit = by[("section + parent", "rq-valves")]
    assert hit == 1.0
    assert all(":p" in unit for unit in ranking)  # parents, not passages
    assert len(ranking) == len(set(ranking))
    assert tokens >= by[("section", "rq-valves")][1]


def test_lenient_hit_counts_the_repeated_year(data_dir: Path) -> None:
    con = duckdb.connect(build_index.index_path(data_dir).as_posix(), read_only=True)
    retriever = run_retrieval.Retriever(con, "section", FakeEncoder())
    variant = run_retrieval.Variant("x", "section", "bm25")
    question = QUESTIONS[1]
    relevant = {"acc-1-2022:1A:section:0": 1}  # only the other year's copy is relevant
    scores = run_retrieval.score_question(con, retriever, variant, question, relevant)
    assert scores["hit_at_10"] == 0.0 and scores["hit_at_10_lenient"] == 1.0


def test_run_needs_labels(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="deallens-golden label"):
        run_retrieval.run(tmp_path, "e2", FakeEncoder())
