"""Retrieval golden set: questions generated from sampled 10-K passages, labelled by quote.

An LLM reads one passage and writes a question it answers, plus the sentences that answer it,
copied word for word (the evidence quote). Relevance is defined by the quote, not by the
passage it came from: any passage, in any chunking strategy, that contains the quote is
relevant. That makes one set of labels serve all of experiment E1's strategies.

Grades: 2 = the quote, in the filing the question asks about; 1 = the same quote in another
year's filing of the same company (text repeated year to year). Strict metrics count grade 2,
lenient ones count both.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from deallens.processing.build_chunks import ITEM_NAMES

PROMPT_VERSION = "retrieval-v1"
SYSTEM = (
    "You write evaluation questions for a search engine over US companies' 10-K filings. "
    "Reply with JSON only."
)
USER = """Company: {company}
Filing: FY{year} 10-K, Item {item} ({item_name})

Passage:
\"\"\"
{text}
\"\"\"

Write one question that an investment analyst screening companies might ask, which this
passage answers.

Rules:
- Name the company and the fiscal year in the question, for example
  "In its FY{year} 10-K, how does {short_name} ...".
- Ask about something specific the company discloses, not about "the passage" or "the text".
- Use your own words. Do not copy any phrase of more than three words from the passage:
  use synonyms and a different sentence structure.
- evidence_quote: copy, word for word, the one to three consecutive sentences of the passage
  that answer the question.
- answer: a one-sentence answer, based only on the passage.
- If the passage has nothing an analyst would ask about (only a heading, a table of numbers
  without labels, or legal boilerplate such as forward-looking statement warnings), set usable
  to false and leave the other fields empty."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "usable": {"type": "boolean"},
        "question": {"type": "string"},
        "evidence_quote": {"type": "string"},
        "answer": {"type": "string"},
    },
    "required": ["usable", "question", "evidence_quote", "answer"],
}

MIN_QUOTE_WORDS = 8
MAX_SHARED_WORDS = 6  # a question sharing a 7-word phrase with the passage is rejected
MIN_COVERAGE = 0.5  # share of the quote a passage must contain to count as relevant
_GENERIC = {
    "inc", "corp", "corporation", "co", "company", "plc", "ltd", "the", "holdings", "holding",
    "group", "lp", "llc", "nv", "sa", "ag", "international", "industries", "technologies",
}  # fmt: skip
# Curly quotes, en and em dashes and no-break spaces, as plain ASCII.
_TRANSLATE = {0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2013: "-", 0x2014: "-",
              0x00A0: " "}  # fmt: skip
_WORD_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class Passage:
    chunk_id: str
    cik: int
    company_name: str
    fiscal_year: int
    item: str
    text: str


def short_name(company_name: str) -> str:
    """'STAR GROUP, L.P.' -> 'Star', the word a question is expected to use for the company."""
    words: list[str] = re.findall(r"[A-Za-z0-9&']+", company_name)
    distinctive = [w for w in words if w.lower() not in _GENERIC]
    return (distinctive or words or [company_name])[0].title()


def prompt(passage: Passage) -> str:
    return USER.format(
        company=passage.company_name,
        year=passage.fiscal_year,
        item=passage.item,
        item_name=ITEM_NAMES[passage.item],
        text=passage.text,
        short_name=short_name(passage.company_name),
    )


def normalize(text: str) -> str:
    """Lower case, plain quotes and dashes, no heading marks, single spaces."""
    text = re.sub(r"(?m)^#+ ", "", text.translate(_TRANSLATE))
    return " ".join(text.lower().split())


def words(text: str) -> list[str]:
    return _WORD_RE.findall(normalize(text))


def longest_shared_phrase(question: str, passage: str, ignore: set[str]) -> int:
    """Length in words of the longest run of words the question copies from the passage."""
    q = [w for w in words(question) if w not in ignore]
    p = words(passage)
    best = 0
    # Dynamic programming over the two word sequences; both are short.
    previous = [0] * (len(p) + 1)
    for qw in q:
        current = [0] * (len(p) + 1)
        for j, pw in enumerate(p, 1):
            if qw == pw:
                current[j] = previous[j - 1] + 1
                best = max(best, current[j])
        previous = current
    return best


def coverage(quote: str, text: str) -> float:
    """Share of the quote (in characters) that the passage contains, from 0 to 1.

    A quote cut by a fixed-size window's edge counts in part: the longest start of the quote
    that ends the passage, or end of the quote that starts it.
    """
    return normalized_coverage(normalize(quote), normalize(text))


def normalized_coverage(q: str, p: str) -> float:
    """`coverage` for a quote and passage already passed through `normalize`."""
    if not q:
        return 0.0
    if q in p:
        return 1.0
    probe = max(1, min(len(q) // 4, 40))
    best = 0
    if q[:probe] in p:
        for k in range(len(q) - 1, probe - 1, -1):
            if p.endswith(q[:k]):
                best = k
                break
    if q[-probe:] in p:
        for k in range(len(q) - 1, max(best, probe - 1), -1):
            if p.startswith(q[-k:]):
                best = k
                break
    return best / len(q)


def check(reply: dict[str, Any], passage: Passage) -> list[str]:
    """Why a generated question is rejected; an empty list means it is accepted."""
    if not reply.get("usable"):
        return ["model marked the passage unusable"]
    question, quote = str(reply.get("question", "")), str(reply.get("evidence_quote", ""))
    reasons = []
    if not question.strip().endswith("?"):
        reasons.append("not a question")
    if len(words(quote)) < MIN_QUOTE_WORDS:
        reasons.append(f"evidence quote shorter than {MIN_QUOTE_WORDS} words")
    elif normalize(quote) not in normalize(passage.text):
        reasons.append("evidence quote is not in the passage word for word")
    name = short_name(passage.company_name).lower()
    if name not in normalize(question):
        reasons.append(f"question does not name the company ({name})")
    if str(passage.fiscal_year) not in question:
        reasons.append(f"question does not name the fiscal year ({passage.fiscal_year})")
    ignore = set(words(passage.company_name)) | {str(passage.fiscal_year)}
    shared = longest_shared_phrase(question, passage.text, ignore)
    if shared > MAX_SHARED_WORDS:
        reasons.append(f"question copies a {shared}-word phrase from the passage")
    return reasons
