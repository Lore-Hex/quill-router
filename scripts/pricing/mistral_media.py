"""Exact default USD input tariffs for Mistral's batch audio models."""
from __future__ import annotations

import re
from decimal import Decimal

from bs4 import BeautifulSoup, Tag


def audio_input_rate(html: str, name: str, unit: str) -> int:
    rates = set()
    for table in BeautifulSoup(html, "html.parser").find_all("table"):
        if any(node.has_attr("hidden") or node.get("aria-hidden") == "true"
               or node.get("data-state") == "inactive" for node in (table, *table.parents)
               if isinstance(node, Tag)):
            continue
        headers = [cell.get_text(" ", strip=True).lower() for cell in table.find_all("th")]
        if len(headers) != 4 or set(headers) != {"model", "input", "cached input", "output"}:
            continue
        for row in table.find_all("tr"):
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
            if len(cells) != 4 or cells[headers.index("model")].removesuffix("\u2197").strip() != name:
                continue
            if any(cells[headers.index(label)] not in {"-", "\u2014"} for label in ("output", "cached input")):
                raise ValueError(f"Unexpected output or cache tariff for {name}")
            match = re.fullmatch(r"\$\s*(\d+(?:\.\d+)?)\s*/\s*" + re.escape(unit), cells[headers.index("input")])
            if not match:
                raise ValueError(f"Invalid {unit} rate for {name}")
            micro = Decimal(match[1]) * 1_000_000
            if micro <= 0 or micro != micro.to_integral_value():
                raise ValueError(f"Invalid fractional or zero tariff for {name}")
            rates.add(int(micro))
    if len(rates) != 1:
        raise ValueError(f"Missing or conflicting {unit} tariff for {name}")
    return rates.pop()
