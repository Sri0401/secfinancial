"""Embedding, index and search tests. A fake encoder stands in for the model: no download."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import duckdb
import pytest
from fakes import PASSAGES, FakeEncoder, FakeReranker, write_chunks

from deallens.processing import build_chunks
from deallens.retrieval import build_embeddings, build_index, search
from deallens.retrieval.rerank import rerank, worth_reranking
from deallens.retrieval.search import Filters, Retriever, rrf


@pytest.fixture(scope="module")
def index(tmp_path_factory: pytest.TempPathFactory) -> Path:
    data_dir = tmp_path_factory.mktemp("data")
    write_chunks(data_dir)
    build_embeddings.build(data_dir, FakeEncoder())
    build_index.build(data_dir)
    return data_dir


@pytest.fixture
def retriever(index: Path) -> Retriever:
    return Retriever.open(index, "section", FakeEncoder())


def companies_years_items(hits: list[search.Hit]) -> list[tuple[int, int, str]]:
    return [(h.cik, h.fiscal_year, h.item) for h in hits]


def test_rrf_adds_reciprocal_ranks() -> None:
    fused = rrf({"a": ["x", "y", "z"], "b": ["y", "w"]}, k=60)
    assert [cid for cid, _ in fused] == ["y", "x", "w", "z"]
    assert fused[0][1] == pytest.approx(1 / 62 + 1 / 61)


def test_rrf_breaks_ties_by_id() -> None:
    assert [cid for cid, _ in rrf({"a": ["b"], "c": ["a"]})] == ["a", "b"]


def test_embeddings_are_unit_vectors_with_token_counts(index: Path) -> None:
    out = build_embeddings.output_dir(index, "fake-model") / "strategy=section"
    rows = duckdb.execute(
        "SELECT count(*), min(list_dot_product(embedding, embedding)), min(n_model_tokens) "
        "FROM read_parquet(?)",
        [(out / "*.parquet").as_posix()],
    ).fetchall()
    assert rows[0][0] == len(PASSAGES)
    assert rows[0][1] == pytest.approx(1.0, abs=1e-5)
    assert rows[0][2] > 2
    assert (out.parent / "_model.json").is_file()


def test_embedding_rerun_skips_unchanged_and_redoes_changed(tmp_path: Path) -> None:
    write_chunks(tmp_path)
    build_embeddings.build(tmp_path, FakeEncoder(), ["section"])

    encoder = FakeEncoder()
    build_embeddings.build(tmp_path, encoder, ["section"])
    assert encoder.documents_encoded == 0

    changed = [(*p[:5], p[5] + " Updated.", p[6]) if p[0] == 2 else p for p in PASSAGES]
    write_chunks(tmp_path, changed)
    build_embeddings.build(tmp_path, encoder, ["section"])
    assert encoder.documents_encoded == sum(p[0] == 2 for p in PASSAGES)  # only Bolt again


def test_embedding_drops_companies_no_longer_chunked(tmp_path: Path) -> None:
    write_chunks(tmp_path)
    build_embeddings.build(tmp_path, FakeEncoder(), ["section"])
    (build_chunks.output_dir(tmp_path) / "strategy=section" / "cik=2.parquet").unlink()
    build_embeddings.build(tmp_path, FakeEncoder(), ["section"])
    out = build_embeddings.output_dir(tmp_path, "fake-model") / "strategy=section"
    assert sorted(p.name for p in out.glob("*.parquet")) == ["cik=1.parquet"]


def test_index_leaves_out_a_model_that_is_not_complete(tmp_path: Path) -> None:
    write_chunks(tmp_path)
    build_embeddings.build(tmp_path, FakeEncoder(), ["section"], limit=1)  # Acme only
    included = build_index.build(tmp_path)
    assert included["section"] == []
    with pytest.raises(RuntimeError, match="no fake-model vector"):
        build_index.build(tmp_path, ["fake-model"])


def test_bm25_matches_words_and_their_stems(retriever: Retriever) -> None:
    hits = retriever.search("supply chain shortage", "bm25", k=3)
    assert companies_years_items(hits)[0] == (2, 2023, "1A")
    assert hits[0].ranks == {"bm25": 1}
    assert hits[0].source_url == "https://www.sec.gov/2/2023.htm"


def test_bm25_orders_passages_whose_scores_differ_only_by_rounding(
    retriever: Retriever, monkeypatch: pytest.MonkeyPatch
) -> None:
    con = duckdb.connect()
    # Stands in for the full-text index: "b" scores higher than "a", by float noise alone.
    con.execute("CREATE TABLE p AS SELECT unnest(['b', 'a', 'c']) AS chunk_id")
    con.execute("CREATE SCHEMA fts_main_p")
    con.execute(
        "CREATE MACRO fts_main_p.match_bm25(id, q) AS "
        "CASE id WHEN 'b' THEN 2.0000000000000004::DOUBLE WHEN 'a' THEN 2.0::DOUBLE ELSE 3.0 END"
    )
    monkeypatch.setattr(retriever, "con", con)
    monkeypatch.setattr(retriever, "passages", "p")
    assert [cid for cid, _ in retriever.bm25_ids("q", 3, Filters())] == ["c", "a", "b"]


def test_bm25_matches_company_names_through_the_context_line(retriever: Retriever) -> None:
    hits = retriever.search("Bolt pumps", "bm25", k=10)
    assert {h.cik for h in hits} == {2}


def test_dense_ranks_the_closest_passage_first(retriever: Retriever) -> None:
    hits = retriever.search("interest rates borrowing cost", "dense", k=2)
    assert companies_years_items(hits)[0] == (1, 2023, "7A")
    assert hits[0].score > hits[1].score


def test_hybrid_fuses_both_rankings(retriever: Retriever) -> None:
    hits = retriever.search("customer revenue", "hybrid", k=3)
    assert hits[0].item == "1A" and hits[0].cik == 1
    assert set(hits[0].ranks) == {"bm25", "dense"}
    assert [h.rank for h in hits] == [1, 2, 3]


@pytest.mark.parametrize("mode", search.MODES)
def test_filters_apply_in_every_mode(retriever: Retriever, mode: search.Mode) -> None:
    hits = retriever.search(
        "customer revenue pumps rates", mode, k=10, filters=Filters(ciks=(1,), fiscal_years=(2023,))
    )
    assert hits and {(h.cik, h.fiscal_year) for h in hits} == {(1, 2023)}

    hits = retriever.search("revenue", mode, k=10, filters=Filters(items=("7",)))
    assert companies_years_items(hits) == [(2, 2023, "7")]


def test_repeat_filter_drops_boilerplate_but_keeps_first_years(retriever: Retriever) -> None:
    hits = retriever.search("customer revenue", "bm25", k=10, filters=Filters(max_repeat_share=0.5))
    assert (1, 2022, "1A") in companies_years_items(hits)  # no year before: kept
    assert (1, 2023, "1A") not in companies_years_items(hits)  # fully repeated: dropped


def test_dense_search_needs_an_encoder(index: Path) -> None:
    with pytest.raises(ValueError, match="need an encoder"):
        Retriever.open(index, "section").search("anything", "dense")


def test_search_cli_prints_bm25_hits(
    index: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEALLENS_DATA_DIR", str(index))
    assert search.main(["steel supply", "--mode", "bm25", "--item", "1A", "--json"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and '"company_name": "Bolt Inc"' in out[0]


def test_search_cli_explains_a_missing_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEALLENS_DATA_DIR", str(tmp_path))
    assert search.main(["anything", "--mode", "bm25"]) == 2
    assert "deallens-index" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        (Filters(), True),
        (Filters(ciks=(1,)), True),
        (Filters(fiscal_years=(2023,)), True),
        (Filters(ciks=(1, 2), fiscal_years=(2023,)), True),
        (Filters(ciks=(1,), fiscal_years=(2022, 2023)), True),
        (Filters(ciks=(1,), fiscal_years=(2023,)), False),
        (Filters(ciks=(1,), fiscal_years=(2023,), items=("1A",)), False),
    ],
)
def test_rerank_is_skipped_only_within_one_filing(filters: Filters, expected: bool) -> None:
    assert worth_reranking(filters) is expected


def test_search_cli_skips_rerank_within_one_filing(
    index: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_model(*args: object, **kwargs: object) -> None:
        raise AssertionError("the reranker should not be loaded")

    monkeypatch.setenv("DEALLENS_DATA_DIR", str(index))
    monkeypatch.setattr("deallens.retrieval.rerank.load_reranker", no_model)
    argv = ["steel supply", "--mode", "bm25", "--cik", "2", "--year", "2023", "--rerank", "--json"]
    assert search.main(argv) == 0
    captured = capsys.readouterr()
    assert "--rerank skipped" in captured.err
    assert '"company_name": "Bolt Inc"' in captured.out


def test_rerank_reorders_candidates_and_keeps_their_first_stage_rank(
    retriever: Retriever,
) -> None:
    query = "Does Bolt build pumps and valves?"
    candidates = retriever.search(query, "bm25", 10)
    reranker = FakeReranker()
    hits = rerank(reranker, query, candidates, k=2)
    assert len(hits) == 2 and [h.rank for h in hits] == [1, 2]
    assert hits[0].text == "We build industrial pumps and valves."
    assert hits[0].score >= hits[1].score
    by_id = {h.chunk_id: h.rank for h in candidates}
    assert all(h.ranks["first_stage"] == by_id[h.chunk_id] for h in hits)
    assert reranker.pairs_scored == len(candidates)
    # The context line is scored too: it names the company and year.
    assert all(t.startswith(("Acme Corp, FY", "Bolt Inc, FY")) for t in reranker.texts_seen)


def test_rerank_can_score_the_passage_text_alone(retriever: Retriever) -> None:
    candidates = retriever.search("pumps", "bm25", 10)
    reranker = FakeReranker()
    rerank(reranker, "pumps", candidates, k=5, with_context=False)
    assert reranker.texts_seen == [h.text for h in candidates]


def test_rerank_ties_keep_the_first_stage_order(retriever: Retriever) -> None:
    candidates = retriever.search("revenue", "bm25", 10)

    class Flat:
        name = "flat"

        def score(self, query: str, texts: Sequence[str]) -> list[float]:
            return [0.0] * len(texts)

    hits = rerank(Flat(), "revenue", candidates, k=10)
    assert [h.chunk_id for h in hits] == [h.chunk_id for h in candidates]
    assert rerank(Flat(), "revenue", [], k=5) == []
