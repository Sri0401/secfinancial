"""Split a 10-K's HTML into its Items and pull out the ones DealLens reads.

Two steps, both plain Python with no I/O, so they run the same locally or inside Spark:
    html_to_blocks  HTML -> the visible text, one string per paragraph or table row
    split_sections  blocks -> the text of Items 1, 1A, 7 and 7A

How a section is found. Every 10-K mentions "Item 1A. Risk Factors" several times: in the table
of contents, as the real heading, sometimes as a header on every page. Each short block that
looks like an Item heading is a candidate. A section runs from a candidate to the next candidate
for a different Item, and the longest such run wins: contents entries sit a line apart, while
the real section runs for pages.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from lxml import etree

TARGET_ITEMS = ("1", "1A", "7", "7A")

# What each Item's title says, per SEC Form 10-K. Matched at the start of the title.
_TITLES = {
    "1": r"(?:description\s+of\s+)?(?:the\s+|our\s+)?business",
    "1A": r"risk\s+factors",
    "1B": r"unresolved\s+staff",
    "1C": r"cyber\s?security",
    "2": r"(?:description\s+of\s+)?propert",
    "3": r"legal\s+proceeding",
    "4": r"mine\s+safety|submission\s+of\s+matters|\(?removed|\(?reserved",
    "5": r"market\s+(?:for|price|information)",
    "6": r"selected\s+(?:consolidated\s+)?financial|\W*removed|\W*reserved",
    "7": r"manage?ment\W{0,2}s?\W{0,2}\s*(?:s\s+)?discussion",
    "7A": r"(?:quantitative|qualitative)\s+(?:and|&)\s+(?:quantitative|qualitative)\s+disclosure",
    "8": r"(?:consolidated\s+)?financial\s+statements",
    "9": r"changes\s+in\s+and\s+disagreements|changes\s+in\s+accountants",
    "9A": r"controls\s+and\s+procedures",
    "9B": r"other\s+information",
    "9C": r"disclosure\s+regarding\s+foreign",
    "10": r"directors",
    "11": r"executive\s+compensation",
    "12": r"security\s+ownership",
    "13": r"certain\s+relationships",
    "14": r"principal\s+account",
    "15": r"exhibit",
    "16": r"form\s+10.k\s+summary|\W*none",
}  # fmt: skip
_TITLE_RE = {item: re.compile(rf"(?:{title})", re.IGNORECASE) for item, title in _TITLES.items()}
# "ITEM I." is a real typo for Item 1; other roman numerals are Parts, not Items.
_LABEL_RE = re.compile(
    r"(?:part\s+[iv]+[\W_]*)?items?\s*(?P<number>\d{1,2}|I(?=[.:]))", re.IGNORECASE
)
_LETTER_RE = re.compile(r"\s*[.(]?\s*([abc])", re.IGNORECASE)
# The rest of "Items 7 and 7A. ..." after its first number.
_COMBINED_RE = re.compile(r"(?:and|&)\s*(?:item\s*)?\d{1,2}\s*\(?[abc]?\)?[\W_]*", re.IGNORECASE)
# A sentence that merely points at an Item ("Item 1A. Risk Factors of this report describes...").
_REFERENCE_RE = re.compile(
    r"\b(?:of|in|to)\s+(?:this|our|the)\s+(?:annual|form|report|10-k)|\b(?:see|refer|herein)\b",
    re.IGNORECASE,
)
_NOT_APPLICABLE_RE = re.compile(r"not\s+(?:applicable|required)|\bn/a\b", re.IGNORECASE)
# Lines that are layout, not content: page numbers and the running link to the contents page.
_PAGE_FURNITURE_RE = re.compile(
    r"(?:page\s*)?(?:[a-z]{1,2}-|[ivx]+-)?\d{1,3}|(?:back to )?table of contents?|index|"
    r"index to form 10-k.{0,20}|"
    r".{0,60}\bform 10-k\W{0,5}(?:page )?\d{0,3}|[.,;:]+|"
    r"part [iv]+|(?:part [iv]+\W+)?item \d{1,2}[abc]?\.?",
    re.IGNORECASE,
)
_MAX_HEADING_CHARS = 250
# Risk-factor titles are often whole bold sentences, sometimes two.
_MAX_EMPHASISED_HEADING_CHARS = 400
_EMPHASIS_TAGS = frozenset({"b", "strong", "i", "em", "u", "h1", "h2", "h3", "h4", "h5", "h6"})
_EMPHASIS_STYLE_RE = re.compile(
    r"font-weight:(?:bold|[6-9]00)|font-style:italic|text-decoration[a-z-]*:underline"
)
_PLAIN_STYLE_RE = re.compile(r"font-weight:(?:normal|[1-5]00)")
# In a section's text, a line that starts with this is a heading.
HEADING_MARK = "## "
_BULLET_RE = re.compile(r"[\u2022\u00b7\u25cf\u25aa\u25a0\u25e6\u2013\u2014*o-]")
# A table cell with more text than this holds a page of prose, not a figure or label.
_LAYOUT_CELL_CHARS = 1_500
# Below this a section is suspect: the splitter found a stub, or the filer put the text elsewhere.
# 7A is legitimately short: many filers say "not applicable" or point to Item 7.
_MIN_CHARS = {"1": 3_000, "1A": 5_000, "7": 5_000, "7A": 1}

_BLOCK_TAGS = frozenset(
    "address blockquote body br center dd div dl dt "  # noqa: SIM905
    "h1 h2 h3 h4 h5 h6 hr li ol p pre table tr ul".split()
)
_SKIPPED_TAGS = frozenset({"ix:header", "script", "style", "head"})
# Zero-width characters go; Windows-1252 punctuation written as a raw control code (&#146; for
# an apostrophe) becomes the character the filer meant.
_CHARACTER_FIXES: dict[int, str | None] = dict.fromkeys(
    map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad")
)
_CHARACTER_FIXES |= {
    code: bytes([code]).decode("cp1252", errors="ignore") or None for code in range(0x80, 0xA0)
}


@dataclass(frozen=True)
class Section:
    item: str
    heading: str
    text: str
    found_by: str  # 'label' ("Item 1A. Risk Factors"), 'title' ("Risk Factors") or 'position'
    next_item: str | None  # the Item whose heading ends this section; None at the document's end
    start: int  # blocks[start] is the heading
    end: int  # blocks[end] is the first block after the section

    @property
    def is_short(self) -> bool:
        return len(self.text) < _MIN_CHARS[self.item]


@dataclass(frozen=True)
class _Heading:
    position: int  # index of the block
    item: str


class Block(str):
    """One paragraph or table row of visible text, and whether it is set as a heading."""

    is_heading: bool

    def __new__(cls, text: str, is_heading: bool = False) -> Block:
        block = super().__new__(cls, text)
        block.is_heading = is_heading
        return block


def html_to_blocks(html: bytes) -> list[Block]:
    """The visible text, one block per paragraph or table row (cells joined with ' | ')."""
    parser = etree.HTMLParser(huge_tree=True, encoding=_encoding(html))
    root = etree.fromstring(html, parser)
    if root is None:
        return []
    blocks: list[Block] = []
    buffer: list[str] = []
    n_letters = {True: 0, False: 0}  # letters in the buffer: emphasised, not emphasised
    emphasis = [False]  # whether text is bold, italic or underlined, per open element
    skipping: etree._Element | None = None
    row_depth = 0
    layout_rows: set[etree._Element] = set()

    def add(text: str | None) -> None:
        if text:
            buffer.append(text)
            n_letters[emphasis[-1]] += sum(map(str.isalpha, text))

    def flush() -> None:
        text = "".join(buffer).translate(_CHARACTER_FIXES)
        cells = [" ".join(cell.split()) for cell in text.split("\x00")]
        cells = [cell for cell in cells if cell]
        if cells:
            # All of it emphasised, in one cell, and no longer than a risk-factor title.
            is_heading = (
                len(cells) == 1
                and n_letters[True] > 0
                and n_letters[False] == 0
                and len(cells[0]) <= _MAX_EMPHASISED_HEADING_CHARS
            )
            blocks.append(Block(" | ".join(cells), is_heading))
        buffer.clear()
        n_letters.update({True: 0, False: 0})

    for event, element in etree.iterwalk(root, events=("start", "end", "comment", "pi")):
        if event in ("comment", "pi"):
            if skipping is None:
                add(element.tail)
            continue
        tag = element.tag
        if event == "start":
            if skipping is not None:
                continue
            if tag in _SKIPPED_TAGS or _is_hidden(element):
                skipping = element
                continue
            _break_before(tag, row_depth, buffer, flush)
            if tag == "tr":
                if _is_layout_row(element):
                    layout_rows.add(element)
                else:
                    row_depth += 1
            emphasis.append(_is_emphasised(element, inherited=emphasis[-1]))
            add(element.text)
        else:
            if skipping is element:
                skipping = None
            elif skipping is None:
                if tag == "tr" and element not in layout_rows:
                    row_depth -= 1
                _break_before(tag, row_depth, buffer, flush)
                emphasis.pop()
            if skipping is None:
                add(element.tail)
    flush()
    return blocks


def _is_emphasised(element: etree._Element, inherited: bool) -> bool:
    style = (element.get("style") or "").replace(" ", "").lower()
    if element.tag in _EMPHASIS_TAGS or _EMPHASIS_STYLE_RE.search(style):
        return True
    return False if _PLAIN_STYLE_RE.search(style) else inherited


def _break_before(tag: str, row_depth: int, buffer: list[str], flush: object) -> None:
    if tag in ("td", "th"):
        buffer.append("\x00")  # cell boundary
    elif tag in _BLOCK_TAGS:
        if row_depth:
            buffer.append(" ")  # a paragraph inside a cell stays on the row's line
        else:
            assert callable(flush)
            flush()


def _is_layout_row(row: etree._Element) -> bool:
    """True for a row used to lay out a page (say, in two columns) rather than hold data."""
    return any(sum(map(len, cell.itertext())) > _LAYOUT_CELL_CHARS for cell in row.iter("td"))


def _is_hidden(element: etree._Element) -> bool:
    style = (element.get("style") or "").replace(" ", "").lower()
    return "display:none" in style


def _encoding(html: bytes) -> str:
    try:
        html.decode("utf-8")
    except UnicodeDecodeError:
        return "cp1252"
    return "utf-8"


def split_sections(blocks: Sequence[str]) -> dict[str, Section]:
    """Find the target Items. An Item that cannot be found is absent from the result."""
    labelled = [h for i in range(len(blocks)) if (h := _labelled_heading(blocks, i))]
    sections = {
        item: section
        for item in TARGET_ITEMS
        if (section := _longest_run(blocks, labelled, item, "label"))
    }
    # Some filers leave out the Item numbers and use the titles alone.
    if any(item not in sections or sections[item].is_short for item in TARGET_ITEMS):
        everything = sorted(
            {h.position: h for h in [*_title_headings(blocks), *labelled]}.values(),
            key=lambda h: h.position,
        )
        for item in TARGET_ITEMS:
            found = sections.get(item)
            if found is None or found.is_short:
                section = _longest_run(blocks, everything, item, "title")
                if section and (found is None or len(section.text) > len(found.text)):
                    sections[item] = section
    if "1" not in sections and "1A" in sections:
        business = _business_before_risk_factors(blocks, labelled, sections["1A"].start)
        if business:
            sections["1"] = business
    return {item: _cut_at_next(blocks, section, sections) for item, section in sections.items()}


def _cut_at_next(blocks: Sequence[str], section: Section, sections: dict[str, Section]) -> Section:
    """End a section where another begins, if that heading was only found in a later pass."""
    inside = [s for s in sections.values() if section.start < s.start < section.end]
    if not inside:
        return section
    first = min(inside, key=lambda s: s.start)
    return replace(
        section,
        text=_text(blocks, section.start, first.start),
        next_item=first.item,
        end=first.start,
    )


def _business_before_risk_factors(
    blocks: Sequence[str], labelled: list[_Heading], risk_factors: int
) -> Section | None:
    """Item 1 when its heading is missing: from 'PART I' (or 'THE COMPANY') to Item 1A."""
    for i in range(risk_factors - 1, -1, -1):
        if any(h.position == i for h in labelled):
            return None  # reached the table of contents
        if re.fullmatch(r"part\W*i|the company", blocks[i], re.IGNORECASE):
            section = Section(
                "1", blocks[i], _text(blocks, i, risk_factors), "position", "1A", i, risk_factors
            )
            if not section.is_short:
                return section
    return None


def _labelled_heading(blocks: Sequence[str], i: int) -> _Heading | None:
    """Read blocks[i] as 'Item 7A. Quantitative ...', or return None if it is not a heading."""
    block = blocks[i]
    match = _LABEL_RE.match(block)
    if not match:
        return None
    number = "1" if match["number"] in "Ii" else match["number"]
    rest = block[match.end() :]
    readings = [(number, rest)]
    if letter := _LETTER_RE.match(rest):
        # "Item 7AQUANTITATIVE" is Item 7A, but "Item 1 Business" is not Item 1B: the title
        # that follows tells them apart.
        readings.insert(0, (number + letter[1].upper(), rest[letter.end() :]))
    for item, after_label in readings:
        if item in _TITLES and _is_heading_title(item, after_label, blocks[i + 1 : i + 2]):
            return _Heading(i, item)
    return None


def _is_heading_title(item: str, after_label: str, next_block: Sequence[str]) -> bool:
    title = _strip_punctuation(after_label)
    if not title and next_block:
        after_label = next_block[0]
        title = _strip_punctuation(after_label)
    if re.match(r"[\W_]*[\"\u201c]", after_label):
        return False  # a quoted title is a cross-reference
    if combined := _COMBINED_RE.match(title):
        title = title[combined.end() :]
    match = _TITLE_RE[item].match(title)
    if not match:
        return False
    if len(title) <= _MAX_HEADING_CHARS:
        return not _REFERENCE_RE.search(title)
    # Heading and text in one paragraph: "Item 1A. Risk Factors The following are ...".
    # A comma after the number marks a sentence instead: "Item 1, Business Segments, provides ...".
    runs_on = re.match(r"[\s.:|\u2013\u2014-]+[A-Z]", title[match.end() :])
    return bool(runs_on) and not after_label.startswith(",")


def _strip_punctuation(text: str) -> str:
    return " ".join(re.sub(r"^[\W_]+", "", text.replace("|", " ")).split())


def _title_headings(blocks: Sequence[str]) -> list[_Heading]:
    """Blocks that are an Item's title and nothing more, e.g. a line reading 'Risk Factors'."""
    headings = []
    for i, block in enumerate(blocks):
        if len(block) > 120 or block[:1].islower() or block.endswith(","):
            continue
        for item, pattern in _WHOLE_TITLE_RE.items():
            if pattern.fullmatch(" ".join(block.split())):
                headings.append(_Heading(i, item))
                break
    return headings


_WHOLE_TITLES = {
    "1": r"(?:description of )?(?:the |our )?business",
    "1A": r"risk factors",
    "1B": r"unresolved staff comments",
    "1C": r"cybersecurity",
    "2": r"properties",
    "3": r"legal proceedings",
    "5": r"market for (?:the )?(?:registrant|company|our)\W?s?.*",
    "7": r"management\W?s discussion and analysis(?: of financial conditions? and results of "
    r"operations?)?(?: \(?md&a\)?)?",
    "7A": r"(?:quantitative|qualitative) and (?:quantitative|qualitative) disclosures? "
    r"(?:about|of|on|regarding) market risks?",
    # Where a filer puts its MD&A at the back, the auditor's report or the statements follow it.
    "8": r"(?:consolidated )?financial statements and supplementa(?:ry|l) data|"
    r"reports? of (?:the )?independent registered public accounting firm|"
    r"management\W?s report on internal control.*|"
    r"(?:statements? of consolidated|consolidated statements? of) (?:income|operations|earnings)",
    "9A": r"controls and procedures",
}
_WHOLE_TITLE_RE = {
    i: re.compile(rf"(?:{t})[\W_]*", re.IGNORECASE) for i, t in _WHOLE_TITLES.items()
}


def _longest_run(
    blocks: Sequence[str], headings: list[_Heading], item: str, found_by: str
) -> Section | None:
    best: Section | None = None
    for n, heading in enumerate(headings):
        if heading.item != item or (n and headings[n - 1].item == item):
            continue  # a repeat of the running page header, already inside the run
        following = next((h for h in headings[n + 1 :] if h.item != item), None)
        end = following.position if following else len(blocks)
        text = _text(blocks, heading.position, end)
        if text and (best is None or len(text) > len(best.text)):
            next_item = following.item if following else None
            best = Section(
                item, blocks[heading.position], text, found_by, next_item, heading.position, end
            )
    return best


def _text(blocks: Sequence[str], heading: int, end: int) -> str:
    """The section's text: the blocks after its heading, without page numbers and the like."""
    body = [b for b in blocks[heading + 1 : end] if not _PAGE_FURNITURE_RE.fullmatch(b)]
    # Keep the heading itself when it carries text: run-on paragraphs, or "... Not applicable."
    if len(blocks[heading]) > _MAX_HEADING_CHARS or (
        not body and _NOT_APPLICABLE_RE.search(blocks[heading])
    ):
        body.insert(0, blocks[heading])

    lines: list[str] = []
    for block in body:
        if lines and _continues(lines[-1], block):
            lines[-1] += f" {block}"
        else:
            lines.append(f"{HEADING_MARK}{block}" if _is_marked_heading(block) else str(block))
    return "\n".join(lines)


def _is_marked_heading(block: str) -> bool:
    return isinstance(block, Block) and block.is_heading


def _continues(line: str, block: str) -> bool:
    """True when a block carries on the line before: a bullet's text, or a page-broken sentence."""
    if _BULLET_RE.fullmatch(line):
        return True
    if "|" in line or "|" in block or line.startswith(HEADING_MARK) or _is_marked_heading(block):
        return False
    return block[:1].islower() and (line[-1:].isalpha() or line.endswith(","))
