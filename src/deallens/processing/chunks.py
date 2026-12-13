"""Cut a section's text into passages for retrieval, in the ways experiment E1 compares.

Plain Python with no I/O, so it runs the same locally or inside Spark:
    fixed_chunks    baseline: equal windows of tokens with an overlap, blind to the text's structure
    section_chunks  whole paragraphs under their headings; never split mid-sentence if avoidable
    repeat_share    how much of a passage the company already said in the year before

Tokens here are words and punctuation marks. An embedding model's own tokenizer splits rare
words and numbers further, so its counts run somewhat higher.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from deallens.processing.sections import HEADING_MARK

_TOKEN_RE = re.compile(r"\w+|[^\w\s]")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])[\"\u201d)]?\s+(?=[A-Z\"\u201c(])")
_WORD_RE = re.compile(r"[a-z]+|\d+")

MAX_TOKENS = 512
MIN_TOKENS = 100  # a heading starts a new chunk only once the current one is at least this long
PARENT_TOKENS = 2_048
_SHINGLE_WORDS = 8


@dataclass(frozen=True)
class Chunk:
    text: str
    n_tokens: int
    heading: str  # the nearest heading at or above the chunk's start; "" when there is none
    parent: int  # chunks that share a number form one larger passage (the "parent document")


def count_tokens(text: str) -> int:
    return len(_TOKEN_RE.findall(text))


def fixed_chunks(text: str, size: int, overlap: int) -> list[Chunk]:
    """Windows of `size` tokens, each repeating the last `overlap` tokens of the one before."""
    if not 0 <= overlap < size:
        raise ValueError("overlap must be at least 0 and smaller than size")
    # The baseline knows nothing about structure, so it does not get the heading marks either.
    plain = "\n".join(line.removeprefix(HEADING_MARK) for line in text.split("\n"))
    spans = [match.span() for match in _TOKEN_RE.finditer(plain)]
    chunks = []
    for n, start in enumerate(range(0, len(spans), size - overlap)):
        window = spans[start : start + size]
        chunks.append(Chunk(plain[window[0][0] : window[-1][1]], len(window), "", n))
        if start + size >= len(spans):
            break
    return chunks


@dataclass(frozen=True)
class _Line:
    text: str
    n_tokens: int
    is_heading: bool


def section_chunks(text: str, max_tokens: int = MAX_TOKENS) -> list[Chunk]:
    """Pack whole lines (paragraphs, table rows) into chunks of at most max_tokens.

    A heading starts a new chunk unless the current one is still short, and always stays with
    the text below it. Only a paragraph longer than max_tokens is split, between sentences.
    """
    groups: list[list[_Line]] = []
    current: list[_Line] = []
    for line in _lines(text, max_tokens):
        size = sum(x.n_tokens for x in current)
        new_topic = line.is_heading and size >= MIN_TOKENS and not current[-1].is_heading
        if current and (new_topic or size + line.n_tokens > max_tokens):
            carried = _trailing_headings(current)
            if len(carried) < len(current):
                groups.append(current[: len(current) - len(carried)])
                current = carried
            if sum(x.n_tokens for x in current) + line.n_tokens > max_tokens:
                groups.append(current)
                current = []
        current.append(line)
    if current:
        groups.append(current)
    return _with_headings_and_parents([g for g in groups if g])


def _with_headings_and_parents(groups: list[list[_Line]]) -> list[Chunk]:
    chunks: list[Chunk] = []
    heading = ""
    parent = parent_tokens = 0
    for group in groups:
        n_tokens = sum(line.n_tokens for line in group)
        if parent_tokens and parent_tokens + n_tokens > PARENT_TOKENS:
            parent, parent_tokens = parent + 1, 0
        parent_tokens += n_tokens

        leading = [line.text for line in group[: _n_leading_headings(group)]]
        if leading:
            heading = leading[-1].removeprefix(HEADING_MARK)
        chunks.append(Chunk("\n".join(line.text for line in group), n_tokens, heading, parent))
        for line in group:
            if line.is_heading:
                heading = line.text.removeprefix(HEADING_MARK)
    return chunks


def _n_leading_headings(group: list[_Line]) -> int:
    return next((i for i, line in enumerate(group) if not line.is_heading), len(group))


def _trailing_headings(group: list[_Line]) -> list[_Line]:
    n = next((i for i, line in enumerate(reversed(group)) if not line.is_heading), len(group))
    return group[len(group) - n :]


def _lines(text: str, max_tokens: int) -> Iterator[_Line]:
    """The section's lines, with any too long for one chunk split up."""
    heading_tokens = 0  # in the headings right above, which need to share the line's first chunk
    for line in text.split("\n"):
        is_heading = line.startswith(HEADING_MARK)
        n_tokens = count_tokens(line)
        room = max_tokens - min(heading_tokens, max_tokens // 2)
        if is_heading and n_tokens <= max_tokens:
            yield _Line(line, n_tokens, True)
            heading_tokens += n_tokens
            continue
        pieces = _split_long(line, room) if n_tokens > room else iter([line])
        for piece in pieces:
            if size := count_tokens(piece):
                yield _Line(piece, size, False)
                heading_tokens = 0


def _split_long(paragraph: str, max_tokens: int) -> Iterator[str]:
    """Split between sentences; a single sentence that is still too long is cut by tokens."""
    piece: list[str] = []
    size = 0
    for sentence in _SENTENCE_END_RE.split(paragraph):
        n_tokens = count_tokens(sentence)
        if piece and size + n_tokens > max_tokens:
            yield " ".join(piece)
            piece, size = [], 0
        if n_tokens > max_tokens:
            yield from (chunk.text for chunk in fixed_chunks(sentence, max_tokens, 0))
        else:
            piece.append(sentence)
            size += n_tokens
    if piece:
        yield " ".join(piece)


def shingles(text: str) -> set[tuple[str, ...]]:
    """Every run of 8 consecutive words, ignoring case, punctuation and the value of numbers.

    Numbers all become '#', so a paragraph that only rolls its dates forward still matches.
    """
    words = ["#" if word[0].isdigit() else word for word in _WORD_RE.findall(text.lower())]
    if len(words) < _SHINGLE_WORDS:
        return {tuple(words)} if words else set()
    return {tuple(words[i : i + _SHINGLE_WORDS]) for i in range(len(words) - _SHINGLE_WORDS + 1)}


def repeat_share(text: str, year_before: set[tuple[str, ...]]) -> float:
    """The share (0 to 1) of a passage's word runs found in last year's version of the section."""
    own = shingles(text)
    return len(own & year_before) / len(own) if own else 0.0
