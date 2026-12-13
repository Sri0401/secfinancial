"""Chunking tests."""

from __future__ import annotations

import re
from itertools import pairwise
from pathlib import Path

import duckdb
import pytest

from deallens.processing import build_chunks, build_sections
from deallens.processing.chunks import (
    MAX_TOKENS,
    count_tokens,
    fixed_chunks,
    repeat_share,
    section_chunks,
    shingles,
)


def paragraph(word: str, n_tokens: int) -> str:
    """A paragraph of 10-token sentences: nine words and a full stop."""
    return " ".join([f"{word.capitalize()} {word} b c d e f g h."] * (n_tokens // 10))


SECTION = "\n".join(
    [
        "Read these risks.",
        "## Customers",
        "## We depend on one customer",
        paragraph("alpha", 300),
        paragraph("beta", 300),
        "## Suppliers",
        paragraph("gamma", 200),
        "## Long story",
        paragraph("delta", 1_300),
        "Segment | 2023 | 2022",
        "Cloud | 10 | 8",
    ]
)


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text)


def test_fixed_chunks_have_equal_windows_that_overlap() -> None:
    text = " ".join(f"w{i}" for i in range(250))
    chunks = fixed_chunks(text, size=100, overlap=20)
    assert [c.n_tokens for c in chunks] == [100, 100, 90]
    for one, following in pairwise(chunks):
        assert words(one.text)[-20:] == words(following.text)[:20]
    assert words(chunks[-1].text)[-1] == "w249"


def test_fixed_chunks_edge_cases() -> None:
    assert fixed_chunks("", 100, 20) == []
    assert len(fixed_chunks("word " * 100, 100, 20)) == 1
    assert fixed_chunks("## Title\nText", 100, 20)[0].text == "Title\nText"  # no heading marks
    with pytest.raises(ValueError, match="overlap"):
        fixed_chunks("a b", 10, 10)


def test_section_chunks_lose_nothing_and_stay_in_the_limit() -> None:
    chunks = section_chunks(SECTION)
    assert words("\n".join(c.text for c in chunks)) == words(SECTION)
    assert all(c.n_tokens == count_tokens(c.text) <= MAX_TOKENS for c in chunks)


def test_headings_stay_with_their_text() -> None:
    chunks = section_chunks(SECTION)
    for chunk in chunks:
        assert not chunk.text.split("\n")[-1].startswith("## "), "a heading was left dangling"
    # Even when the paragraph below is too long to fit in one chunk with it.
    long_story = [c for c in chunks if c.heading == "Long story"]
    assert long_story[0].text.startswith("## Long story\nDelta")
    assert len(long_story) >= 3


def test_chunks_carry_the_nearest_heading() -> None:
    by_start = {
        c.text.split("\n")[-1].split()[0].lower(): c.heading for c in section_chunks(SECTION)
    }
    # The first chunk opens with plain text, so no heading applies at its start.
    assert by_start["alpha"] == ""
    assert by_start["beta"] == "We depend on one customer"
    assert by_start["gamma"] == "Suppliers"


def test_long_paragraph_is_split_between_sentences() -> None:
    chunks = section_chunks(paragraph("delta", 1_300))
    assert all(c.text.endswith(".") and c.text.startswith("Delta") for c in chunks)
    # One endless sentence can only be cut by length.
    assert [c.n_tokens for c in section_chunks("word " * 1_000)] == [512, 488]


def test_parents_group_neighbouring_chunks() -> None:
    chunks = section_chunks("\n".join(paragraph(f"w{i}", 500) for i in range(9)))
    assert [c.parent for c in chunks] == [0, 0, 0, 0, 1, 1, 1, 1, 2]


def test_repeat_share_ignores_numbers_and_spots_new_text() -> None:
    old = "As of December 31, 2022 we had 14 customers that each made up a tenth of our revenue."
    rolled_forward = old.replace("2022", "2023").replace("14", "9")
    new = "A cyber attack in March stopped production at two of our largest plants for weeks."
    assert repeat_share(rolled_forward, shingles(old)) == 1.0
    assert repeat_share(new, shingles(old)) == 0.0
    assert 0.3 < repeat_share(f"{rolled_forward} {new}", shingles(old)) < 0.7
    assert repeat_share("", shingles(old)) == 0.0


def section_row(year: int, text: str) -> dict[str, object]:
    return {
        "accession_number": f"0000000001-{year}", "cik": 1, "company_name": "ACME",
        "sector_key": "software", "fiscal_year": year, "filed_date": f"{year + 1}-02-15",
        "item": "1A", "heading": "Item 1A. Risk Factors", "text": text, "n_chars": len(text),
        "found_by": "label", "source_url": "https://www.sec.gov/x", "source_sha256": "abc",
    }  # fmt: skip


def test_build_writes_every_strategy(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="deallens-sections"):
        build_chunks.build(tmp_path)

    # FY2021 is missing, so FY2022 has no year before to compare with.
    rows = [section_row(year, SECTION) for year in (2019, 2020, 2022)]
    build_sections.write_parquet(rows, build_sections.output_path(tmp_path))
    stale = build_chunks.output_dir(tmp_path) / "strategy=section" / "cik=99.parquet"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"left over from an earlier run")

    totals = build_chunks.build(tmp_path, workers=1)
    assert not stale.exists()
    assert set(totals) == {"fixed_512", "fixed_1024", "section"}

    files = f"{build_chunks.output_dir(tmp_path).as_posix()}/*/*.parquet"
    found = duckdb.execute(
        "select strategy, count(*), count(distinct chunk_id) "
        f"from read_parquet('{files}', hive_partitioning=true) group by strategy"
    ).fetchall()
    assert {strategy: n for strategy, n, _ in found} == totals
    assert all(n == n_ids for _, n, n_ids in found)

    repeats = duckdb.execute(
        "select fiscal_year, min(repeat_share), max(repeat_share) "
        f"from read_parquet('{files}') group by 1 order by 1"
    ).fetchall()
    assert repeats == [(2019, None, None), (2020, 1.0, 1.0), (2022, None, None)]

    [(context,)] = duckdb.execute(
        f"select context from read_parquet('{files}') where fiscal_year = 2020 "
        "and heading = 'Suppliers'"
    ).fetchall()
    assert context == "ACME, FY2020 10-K, Item 1A Risk Factors, Suppliers"
