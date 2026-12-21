"""Check that every number in a sentence appears in the sources it cites."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

TOLERANCE = 0.01  # models round: 36.12% may be written 36%

_SCALES = {
    "trillion": 1e12, "billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6, "mm": 1e6, "m": 1e6,
    "thousand": 1e3, "k": 1e3,
}  # fmt: skip
# Digits that name something and are not a figure: 10-K, Item 7A, FY2023, 3-year, 2024.
_LABELS = re.compile(
    r"\b10-[KQ](?:/A)?\b|\bItems?\s+\d+[A-C]?\b|\bFY\s?'?\d{2,4}\b|\b\d+-(?:year|month|day)s?\b"
    r"|(?<![\d.,$])(?:19|20)\d{2}(?![\d%]|[.,]\d|\s*(?:%|percent|[mbtr]+illion))",
    re.IGNORECASE,
)
_NUMBER = re.compile(
    r"(?<![\w.])\$?\s?(?P<digits>\d[\d,]*(?:\.\d+)?|\.\d+)"
    r"(?:\s?(?P<unit>%|(?:percent|trillion|billion|million|thousand)\b)"
    r"|(?P<suffix>bn|mm|[bmk])\b)?(?![A-Za-z])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Number:
    text: str
    value: float  # with its scale applied: "$2.5 billion" is 2.5e9, "36%" is 0.36
    written: float  # the digits alone: 2.5, 36


def find(text: str) -> list[Number]:
    found = []
    for match in _NUMBER.finditer(_LABELS.sub(" ", text)):
        written = float(match["digits"].replace(",", ""))
        unit = (match["unit"] or match["suffix"] or "").lower()
        scale = 0.01 if unit in ("%", "percent") else _SCALES.get(unit, 1.0)
        found.append(Number(match[0].strip(), written * scale, written))
    return found


def unsupported(claim: str, values: Iterable[float], passages: Iterable[str]) -> list[str]:
    """The claim's numbers found neither in the query results nor in the cited passages.

    Signs are ignored ("a loss of $5 million" is -5000000). Filings give tables in thousands or
    millions, so a passage also supports a number written with the same digits.
    """
    exact = list(values)
    cited = [n for passage in passages for n in find(passage)]
    return [
        n.text
        for n in find(claim)
        if not any(_close(n.value, v) for v in exact)
        and not any(_close(n.value, c.value) or _close(n.written, c.written) for c in cited)
    ]


def _close(a: float, b: float) -> bool:
    return abs(abs(a) - abs(b)) <= TOLERANCE * abs(b)
