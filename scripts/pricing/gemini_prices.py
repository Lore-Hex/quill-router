"""Select Google's dated Standard token prices before sandboxed parsing."""

import re
from datetime import UTC, date, datetime, timedelta

from bs4 import BeautifulSoup

# A rate may name the input modalities it covers, "$1.00 (text / image / video /
# audio) through ...", and Markdoc may end the first line with a "\\" hard break
# (Gemini Robotics ER 2 Preview uses both).
_MODALITIES = r"(?:\s*\([^()\n]*\))?"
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


def price_source_before_change(source: str, *, today: date | None = None) -> str | None:
    """The page as it read on the day before its last dated change that has come, if it states one."""
    today = today or datetime.now(UTC).date()
    starts = {datetime.strptime(match[4], "%B %d, %Y").date() for match in _SCHEDULE.finditer(standard_document(source))}
    come = [start for start in starts if start <= today]
    return current_price_source(source, today=max(come) - timedelta(days=1)) if come else None


def current_price_source(source: str, *, today: date | None = None) -> str:
    """Resolve adjacent dated rates; malformed schedules remain rejected by the parser."""
    today = today or datetime.now(UTC).date()

    def select(match: re.Match[str]) -> str:
        through = datetime.strptime(match[2], "%B %d, %Y").date()
        starting = datetime.strptime(match[4], "%B %d, %Y").date()
        if starting != through + timedelta(days=1):
            raise ValueError("gemini: overlapping or discontinuous price schedule")
        return "$" + (match[1] if today <= through else match[3])

    return _SCHEDULE.sub(select, standard_document(source))
