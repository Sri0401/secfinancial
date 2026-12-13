"""Section splitter tests. Each odd format below was seen in a real 10-K (named in the comment)."""

# ruff: noqa: RUF001 - curly quotes are what the filings contain

from __future__ import annotations

import gzip
import json
from pathlib import Path

import duckdb
import pytest

from deallens.processing import build_sections
from deallens.processing.sections import Section, html_to_blocks, split_sections

BUSINESS = "We make software. " * 300
RISKS = "Our largest customer may leave. " * 300
MDA = "Revenue grew. " * 600
MARKET = "We hold euros. " * 20
CONTENTS = [
    "Item 1. | Business | 4", "Item 1A. | Risk Factors | 9", "Item 1B. | Unresolved Staff Comments",
    "Item 7. | Management’s Discussion and Analysis | 30",
    "Item 7A. | Quantitative and Qualitative Disclosures About Market Risk | 40",
    "Item 8. | Financial Statements and Supplementary Data | 42",
]  # fmt: skip


def filing(**headings: str) -> list[str]:
    """A 10-K's blocks: contents page, then each section. Keyword arguments replace headings."""
    h = {
        "business": "Item 1. Business",
        "risks": "Item 1A. Risk Factors",
        "staff": "Item 1B. Unresolved Staff Comments",
        "mda": "Item 7. Management’s Discussion and Analysis of Financial Condition",
        "market": "Item 7A. Quantitative and Qualitative Disclosures About Market Risk",
        "statements": "Item 8. Financial Statements and Supplementary Data",
    } | headings
    return [
        *CONTENTS,
        "PART I", h["business"], BUSINESS, h["risks"], RISKS, h["staff"], "None.",
        h["mda"], MDA, h["market"], MARKET, h["statements"], "Balance sheet",
    ]  # fmt: skip


def texts(blocks: list[str]) -> dict[str, str]:
    return {item: section.text for item, section in split_sections(blocks).items()}


EXPECTED = {"1": BUSINESS, "1A": RISKS, "7": MDA, "7A": MARKET}


def test_sections_are_the_body_not_the_contents_page() -> None:
    assert texts(filing()) == EXPECTED


@pytest.mark.parametrize(
    "headings",
    [
        {"business": "ITEM I. BUSINESS"},  # HubSpot: a roman numeral
        {"mda": "Item 7. | MANAGMENT'S DISCUSSION AND ANALYSIS"},  # Barnes & Noble: a typo
        {"market": "ITEM 7AQUANTITATIVE AND QUALITATIVE DISCLOSURES"},  # ResMed: no space
        {"business": "ITEM 1.BUSINESS", "risks": "ITEM 1A | RISK FACTORS"},  # Glaukos; Gencor
        {"statements": "ITEM 8. FINANCIAL | STATEMENTS AND SUPPLEMENTARY DATA"},  # Gorman-Rupp
        {"risks": "RISK FACTORS"},  # Kennametal: no Item number
        {"business": "Overview"},  # Fastly: no Item 1 heading, so it starts at PART I
    ],
)
def test_odd_headings_are_recognised(headings: dict[str, str]) -> None:
    found = texts(filing(**headings))
    if headings == {"business": "Overview"}:
        found["1"] = found["1"].removeprefix("Overview\n")
    assert found == EXPECTED


@pytest.mark.parametrize(
    "sentence",
    [
        "Item 7. Management’s Discussion and Analysis of this report describes our results.",
        "Item 7A. “Quantitative and Qualitative Disclosures About Market Risk”",  # Xylem
        "Item 1, Business Segments, provides an overview of each. " + "More words. " * 30,  # 3M
        "Item 99. Business",
    ],
)
def test_sentences_that_mention_an_item_do_not_end_a_section(sentence: str) -> None:
    blocks = filing()
    blocks.insert(blocks.index(RISKS) + 1, sentence)
    assert texts(blocks)["1A"] == f"{RISKS}\n{sentence}"
    assert texts(blocks)["7"] == MDA


def test_running_page_headers_and_page_numbers() -> None:
    blocks = filing()
    at = blocks.index(MDA) + 1
    blocks[at:at] = ["31", "Table of Contents", "Item 7. Management’s Discussion (continued)", MDA]
    section = split_sections(blocks)["7"]
    # The repeated header does not split the section, and page furniture is dropped.
    assert section.text.startswith(MDA) and section.text.endswith(MDA)
    assert "31\n" not in section.text and "Table of Contents" not in section.text


def test_discussion_placed_after_the_item_list() -> None:
    # Deere, Eaton: Item 7 only points to the MD&A, which comes at the back of the report.
    blocks = filing()
    blocks[blocks.index(MDA)] = "See the information below."
    blocks += ["MANAGEMENT’S DISCUSSION AND ANALYSIS", MDA,
               "Report of Independent Registered Public Accounting Firm", "Audited"]  # fmt: skip
    section = split_sections(blocks)["7"]
    assert (section.text, section.found_by) == (MDA, "title")


def test_not_applicable_in_the_heading_is_kept() -> None:
    heading = (
        "Item 7A. Quantitative and Qualitative Disclosures About Market Risk - Not applicable."
    )
    blocks = filing(market=heading)
    blocks.remove(MARKET)
    assert texts(blocks)["7A"] == heading


def test_missing_item_is_absent_not_guessed() -> None:
    blocks = [b for b in filing() if "7A" not in b and b != MARKET]
    assert set(split_sections(blocks)) == {"1", "1A", "7"}


def test_html_to_blocks_keeps_visible_text_only() -> None:
    html = (
        "<html><head><title>x</title></head><body><ix:header>tags</ix:header>"
        "<div style='display: none'>hidden</div><!-- note -->"
        "<p>Our&nbsp;<b>largest</b>\n customer</p>tail"
        "<table><tr><td><p>Revenue</p></td><td></td><td>1,100</td></tr></table>"
        "<p>management&#146;s\u200b view</p></body></html>"
    )
    assert html_to_blocks(html.encode()) == [
        "Our largest customer", "tail", "Revenue | 1,100", "management’s view",
    ]  # fmt: skip


def test_page_laid_out_as_a_table_is_split_into_paragraphs() -> None:
    # Tennant: each page is a two-column table, so a whole page sits in one cell.
    page = f"<p>ITEM 1 - Business</p><p>{BUSINESS}</p>"
    html = f"<html><body><table><tr><td>{page}</td><td><p>right</p></td></tr></table></body></html>"
    blocks = html_to_blocks(html.encode())
    assert blocks[0] == "ITEM 1 - Business" and blocks[-1] == "right"


def test_windows_1252_documents_are_decoded() -> None:
    html = "<html><body><p>Management’s</p></body></html>".encode("cp1252")
    assert html_to_blocks(html) == ["Management’s"]


def write_filing(data_dir: Path, accession: str, blocks: list[str]) -> None:
    folder = data_dir / "raw" / "sec_10k" / "1"
    folder.mkdir(parents=True, exist_ok=True)
    body = "".join(f"<p>{block}</p>" for block in blocks)
    html = f"<html><body>{body}</body></html>".encode()
    (folder / f"{accession}.htm.gz").write_bytes(gzip.compress(html))
    manifest = {
        "accession_number": accession, "cik": 1, "company_name": "ACME", "sector_key": "software",
        "fiscal_year": 2023, "filed_date": "2024-02-15", "source_url": "https://www.sec.gov/x",
        "sha256": "abc",
    }  # fmt: skip
    (folder / f"{accession}.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_build_writes_one_row_per_filing_and_item(tmp_path: Path) -> None:
    write_filing(tmp_path, "0000000001-24-000001", filing())
    no_risks = [b for b in filing() if "Risk Factors" not in b]
    write_filing(tmp_path, "0000000001-24-000002", no_risks)

    problems = build_sections.build(tmp_path, workers=1)
    assert problems == ["0000000001-24-000002.htm.gz: no Item 1A"]

    output = build_sections.output_path(tmp_path).as_posix()
    rows = duckdb.execute(
        f"select accession_number, item, n_chars = length(text), source_url from '{output}' "
        "order by 1, 2"
    ).fetchall()
    assert [row[:2] for row in rows] == [
        *(("0000000001-24-000001", item) for item in ("1", "1A", "7", "7A")),
        *(("0000000001-24-000002", item) for item in ("1", "7", "7A")),
    ]
    assert all(row[2] and row[3] == "https://www.sec.gov/x" for row in rows)


def test_headings_are_marked_and_broken_lines_rejoined() -> None:
    html = (
        "<html><body><p>ITEM 1A. RISK FACTORS</p>"
        "<p style='font-weight:700'>We depend on one customer.</p>"
        "<p><span style='font-style:italic'>It</span> may leave, and</p><p>12</p><p>take staff.</p>"
        "<p>\u2022</p><p>A bullet</p>"
        "<p style='font-weight:bold'>Not all <span style='font-weight:400'>bold</span></p>"
        "<table><tr><td><b>Total</b></td><td><b>5</b></td></tr></table>"
        "<p>Item 1B. Unresolved Staff Comments</p></body></html>"
    )
    section = split_sections(html_to_blocks(html.encode()))["1A"]
    assert section.text.split("\n") == [
        "## We depend on one customer.",
        "It may leave, and take staff.",
        "\u2022 A bullet",
        "Not all bold",
        "Total | 5",
    ]


def test_short_section_is_flagged() -> None:
    assert Section("7", "Item 7.", "See page 40.", "label", "8", 0, 2).is_short
