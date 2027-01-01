"""Select Google's dated Standard token prices before sandboxed parsing."""

import re
from datetime import UTC, date, datetime, timedelta

from bs4 import BeautifulSoup

# A rate may name the input modalities it covers, "$1.00 (text / image / video /
# audio) through ...", and Markdoc may end the first line with a "\\" hard break
# (Gemini Robotics ER 2 Preview uses both).
_MODALITIES = r"(?:\s*\(([^()\n]*)\))?"
_SCHEDULE = re.compile(
    r"\$(\d+(?:\.\d+)?)" + _MODALITIES + r"\s+through\s+([A-Za-z]+ \d{1,2}, \d{4})\.\s*"
    r"(?:\\\\\s*)?"
    r"\$(\d+(?:\.\d+)?)" + _MODALITIES + r"\s+starting\s+([A-Za-z]+ \d{1,2}, \d{4})\.",
    re.IGNORECASE,
)


def pricing_document(source: str) -> str:
    """Map AI Studio's Markdown-with-HTML tables to the existing Standard tab contract."""
    if re.search(r"<(?:!doctype\s+html|html|noscript)\b", source, re.I):
        blocks = BeautifulSoup(source, "html.parser").select("noscript > pre")
        if len(blocks) != 1:
            raise ValueError("gemini: missing or ambiguous pricing document")
        source = blocks[0].get_text()
    if not re.search(r"(?m)^Standard\s*$", source):
        return source

    sections = re.split(r"(?m)(?=^## )", source)
    for i, section in enumerate(sections):
        heading, _, body = section.partition("\n")
        if not heading.startswith(("## Gemini ", "## Pricing")):
            continue
        tables = list(re.finditer(r"(?ms)^Standard\s*(<table>.*?</table>)", body))
        if not tables:
            continue
        if len(tables) != 1 or '{% tab title="Standard" %}' in body:
            raise ValueError("gemini: ambiguous Standard table")
        rows = [
            [" ".join(c.get_text(" ", strip=True).split()) for c in r.find_all(["th", "td"], recursive=False)]
            for r in BeautifulSoup(tables[0][1], "html.parser").find_all("tr")
        ]
        # Ignore non-token meters (seconds, requests, etc.), never use the
        # adjacent Batch table as a substitute for absent Standard rates.
        if not rows or rows[0] != ["Feature", "Free Tier", "Paid Tier, per 1M tokens in USD"]:
            continue
        prices = [r for r in rows[1:] if r and r[0].startswith(("Input price", "Output price", "Context caching price"))]
        if any(len(r) != 3 for r in prices) or len({r[0] for r in prices}) != len(prices):
            raise ValueError("gemini: ambiguous Standard price rows")
        table = "\n---\n".join("\n".join("* " + cell for cell in r) for r in [rows[0], *prices])
        tab = '{% tab title="Standard" %}\n{% table %}\n' + table + '\n{% /table %}\n{% /tab %}'
        heading = re.sub(r'\{#([\w.-]+)\}\s*$', r'{% id="\1" %}', heading)
        start, end = tables[0].span()
        sections[i] = heading + "\n" + body[:start] + tab + body[end:]
    return "".join(sections)


def standard_document(source: str) -> str:
    """The page as headings and Standard tables, in the form that the parsers read."""
    # Preserve the older standalone HTML tariff, parsed by its h2/h3 headings.
    if re.search(r"<h2\b", source, re.I) and not re.search(r"<noscript\b", source, re.I):
        return source
    return pricing_document(source)


def price_sources_before_changes(source: str, *, today: date | None = None) -> list[str]:
    """The page as it read on the day before each of its dated changes that has come.

    The parser takes a cell's first amount for the text price. Where that is a
    dated rate that does not cover text (audio, say), the page says nothing about
    a change of the text price, and $0 stands for that.
    """
    today = today or datetime.now(UTC).date()
    document = standard_document(source)
    starts = {_day(match[6]) for match in _SCHEDULE.finditer(document)}
    return [_resolve(document, start - timedelta(days=1), text_only=True) for start in sorted(starts) if start <= today]


def current_price_source(source: str, *, today: date | None = None) -> str:
    """Resolve adjacent dated rates; malformed schedules remain rejected by the parser."""
    return _resolve(standard_document(source), today or datetime.now(UTC).date())


def _day(text: str) -> date:
    return datetime.strptime(text, "%B %d, %Y").date()


def _resolve(document: str, day: date, *, text_only: bool = False) -> str:
    def select(match: re.Match[str]) -> str:
        through, starting = _day(match[3]), _day(match[6])
        if starting != through + timedelta(days=1):
            raise ValueError("gemini: overlapping or discontinuous price schedule")
        if text_only and any(covers is not None and "text" not in covers.casefold() for covers in (match[2], match[5])):
            return "$0"
        return "$" + (match[1] if day <= through else match[4])

    return _SCHEDULE.sub(select, document)
