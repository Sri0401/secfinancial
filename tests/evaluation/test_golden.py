"""Golden-set tests. A fake Ollama server answers: no model is run."""

# ruff: noqa: RUF001 - curly quotes are what the filings contain

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest

from deallens.evaluation import build_golden, golden
from deallens.evaluation.ollama import OllamaClient, OllamaError
from deallens.processing import build_chunks

MODEL = "test-model:4b"
FILLER = " ".join(f"Filler sentence number {i} says little of note." for i in range(12))
RISK = "Our largest customer, Walmart, accounted for 31% of net sales in fiscal 2023."
PASSAGE = golden.Passage("c1", 1, "ACME CORP", 2023, "1A", f"## Customers\n{RISK} {FILLER}")
GOOD = {
    "usable": True,
    "question": "In its FY2023 10-K, how dependent is Acme on a single retail buyer?",
    "evidence_quote": RISK,
    "answer": "Walmart made up 31% of net sales.",
}


def test_short_name_drops_legal_words() -> None:
    assert golden.short_name("STAR GROUP, L.P.") == "Star"
    assert golden.short_name("3M CO") == "3M"
    assert golden.short_name("The Home Depot, Inc.") == "Home"


def test_normalize_plain_quotes_no_headings_single_spaces() -> None:
    assert golden.normalize("## Risk\nWe “may”  fail — now") == 'risk we "may" fail - now'


def test_coverage_whole_partial_and_none() -> None:
    quote = "alpha beta gamma delta epsilon zeta eta theta"
    assert golden.coverage(quote, f"before {quote} after") == 1.0
    # A window ends half way through the quote, the next one starts there.
    assert golden.coverage(quote, "before alpha beta gamma delta") == pytest.approx(
        len("alpha beta gamma delta") / len(quote)
    )
    assert golden.coverage(quote, "epsilon zeta eta theta after") == pytest.approx(
        len("epsilon zeta eta theta") / len(quote)
    )
    assert golden.coverage(quote, "nothing in common here") == 0.0
    assert golden.coverage("", "anything") == 0.0


def test_coverage_ignores_curly_quotes_and_heading_marks() -> None:
    assert golden.coverage('the "Company" sells', "## The “Company” sells pumps") == 1.0


def test_longest_shared_phrase_ignores_given_words() -> None:
    passage = "the company sells industrial pumps to oil producers"
    assert golden.longest_shared_phrase("Who buys its industrial pumps?", passage, set()) == 2
    assert golden.longest_shared_phrase("Acme sells pumps", "acme sells pumps", {"acme"}) == 2


def test_check_accepts_a_good_question() -> None:
    assert golden.check(GOOD, PASSAGE) == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"usable": False}, "unusable"),
        ({"question": "In FY2023 does Acme rely on one buyer."}, "not a question"),
        ({"evidence_quote": "31% of net sales"}, "shorter than"),
        (
            {"evidence_quote": "Our biggest customer bought nearly a third of our goods."},
            "word for",
        ),
        ({"question": "In FY2023, how dependent is the firm on one buyer?"}, "name the company"),
        ({"question": "How dependent is Acme on a single retail buyer?"}, "fiscal year"),
        ({"question": f"In FY2023, had Acme's {RISK[4:-18]}?"}, "copies a"),
    ],
)
def test_check_rejects(change: dict[str, Any], reason: str) -> None:
    reasons = golden.check(GOOD | change, PASSAGE)
    assert any(reason in r for r in reasons), reasons


def test_prompt_names_company_year_and_item() -> None:
    text = golden.prompt(PASSAGE)
    assert "Company: ACME CORP" in text and "FY2023 10-K, Item 1A (Risk Factors)" in text
    assert "how does Acme" in text and RISK in text


# --- generate and label, end to end on a tiny data set -------------------------------------

# (cik, company, year, item, text) for the `section` strategy; the fixed strategies get the
# same texts, so labels can be checked across strategies.
SECTIONS = [
    (1, "ACME CORP", 2022, "1A", f"## Customers\n{RISK} {FILLER}"),
    (1, "ACME CORP", 2023, "1A", f"## Customers\n{RISK} {FILLER}"),  # repeated a year later
    (1, "ACME CORP", 2023, "7", f"Net sales rose on demand for pumps in every region. {FILLER}"),
    (2, "BOLT INC", 2023, "1", f"Bolt makes valves for water utilities across Europe. {FILLER}"),
    (2, "BOLT INC", 2023, "7A", "Too short to sample."),
]


def write_chunks(data_dir: Path) -> None:
    for strategy in build_chunks.STRATEGIES:
        by_cik: dict[int, list[list[Any]]] = {}
        for i, (cik, company, year, item, text) in enumerate(SECTIONS):
            chunk_id = f"acc-{cik}-{year}:{item}:{strategy}:{i}"
            n_tokens = len(text.split())
            row = [chunk_id, f"acc-{cik}-{year}", cik, company, "x", year, item, i, ""]
            row += ["ctx", text, n_tokens, f"{chunk_id}:p0", None, "https://www.sec.gov/x"]
            by_cik.setdefault(cik, []).append(row)
        for cik, rows in by_cik.items():
            path = build_chunks.output_dir(data_dir) / f"strategy={strategy}" / f"cik={cik}.parquet"
            build_chunks._write(rows, path)


def fake_ollama(reply: Callable[[str], dict[str, Any] | str], calls: list[str]) -> OllamaClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL}]})
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.0-test"})
        body = json.loads(request.content)
        assert body["model"] == MODEL and body["stream"] is False and body["format"]
        user = body["messages"][1]["content"]
        calls.append(user)
        content = reply(user)
        content = content if isinstance(content, str) else json.dumps(content)
        return httpx.Response(200, json={"message": {"role": "assistant", "content": content}})

    return OllamaClient(transport=httpx.MockTransport(handler))


def answer_from_prompt(user: str) -> dict[str, Any]:
    """Quote the passage's first sentence and ask about it in other words."""
    company = re.search(r"Company: (.+)", user)
    year = re.search(r"Filing: FY(\d{4})", user)
    passage = user.split('"""')[1].strip()
    first = re.sub(r"^## .*\n", "", passage).split(". ")[0] + "."
    assert company and year
    name = golden.short_name(company.group(1))
    return {
        "usable": True,
        "question": f"What did {name} disclose in its FY{year.group(1)} annual report?",
        "evidence_quote": first,
        "answer": "Something.",
    }


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    write_chunks(tmp_path)
    return tmp_path


def test_sample_is_seeded_balanced_and_skips_short_passages(data_dir: Path) -> None:
    sample = build_golden.sample_passages(data_dir, per_item=5, seed=13)
    assert sample == build_golden.sample_passages(data_dir, per_item=5, seed=13)
    keys = [(p.cik, p.item) for p in sample]
    assert len(keys) == len(set(keys))  # one per company and Item
    assert (2, "7A") not in keys  # too short
    assert {p.item for p in sample} == {"1A", "7", "1"}


def test_generate_records_every_reply_and_resumes(data_dir: Path) -> None:
    calls: list[str] = []
    outcomes = build_golden.generate(data_dir, fake_ollama(answer_from_prompt, calls), MODEL)
    assert outcomes["accepted"] == len(calls) == 3
    target = build_golden.output_dir(data_dir)
    questions = [json.loads(line) for line in (target / "questions.jsonl").open()]
    assert {q["cik"] for q in questions} == {1, 2}
    assert json.loads((target / "manifest.json").read_text())["model"] == MODEL

    calls.clear()
    build_golden.generate(data_dir, fake_ollama(answer_from_prompt, calls), MODEL)
    assert calls == []  # every sampled passage was tried already


def test_generate_keeps_rejected_and_malformed_replies(data_dir: Path) -> None:
    replies = iter([{**GOOD, "usable": False}, "not json", answer_from_prompt])
    calls: list[str] = []

    def reply(user: str) -> dict[str, Any] | str:
        r = next(replies)
        return r(user) if callable(r) else r

    outcomes = build_golden.generate(data_dir, fake_ollama(reply, calls), MODEL)
    assert outcomes == {"accepted": 1, "model marked the passage unusable": 1, "no valid reply": 1}
    rows = (build_golden.output_dir(data_dir) / "candidates.jsonl").read_text().splitlines()
    assert len(rows) == 3


def test_generate_refuses_other_settings_on_resume(data_dir: Path) -> None:
    build_golden.generate(data_dir, fake_ollama(answer_from_prompt, []), MODEL, limit=1)
    with pytest.raises(RuntimeError, match="seed"):
        build_golden.generate(data_dir, fake_ollama(answer_from_prompt, []), MODEL, seed=99)


def test_generate_needs_the_model_pulled(data_dir: Path) -> None:
    with pytest.raises(OllamaError, match="ollama pull other"):
        build_golden.generate(data_dir, fake_ollama(answer_from_prompt, []), "other")


def test_label_grades_same_and_other_years_in_every_strategy(data_dir: Path) -> None:
    build_golden.generate(data_dir, fake_ollama(answer_from_prompt, []), MODEL)
    summary = build_golden.label(data_dir)
    assert all(s["questions_without_evidence"] == 0 for s in summary.values())

    qrels = duckdb.execute(
        "SELECT q.item, q.fiscal_year AS asked, r.fiscal_year, r.grade, r.strategy "
        "FROM read_parquet(?) r JOIN read_json(?) q USING (question_id)",
        [
            (build_golden.output_dir(data_dir) / "qrels.parquet").as_posix(),
            (build_golden.output_dir(data_dir) / "questions.jsonl").as_posix(),
        ],
    ).fetchall()
    risk = sorted({(asked, year, grade) for item, asked, year, grade, _ in qrels if item == "1A"})
    asked = risk[0][0]
    other = 2022 if asked == 2023 else 2023
    assert risk == sorted([(asked, asked, 2), (asked, other, 1)])  # the repeated text: grade 1
    assert {s for *_, s in qrels} == set(build_chunks.STRATEGIES)


def test_ollama_client_explains_a_missing_server() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(OllamaError, match="install Ollama"):
        OllamaClient(transport=httpx.MockTransport(refuse)).version()
