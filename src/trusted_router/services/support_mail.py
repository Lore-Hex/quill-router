"""Display-only rendering of untrusted support submissions for email."""

import re
import unicodedata

_SEPARATORS = str.maketrans({
    ":": " [colon] ", "/": " [slash] ", "\\": " [backslash] ", "@": " [at] ",
    "&": " [amp] ", "%": " [percent] ", "<": " [lt] ", ">": " [gt] ",
})


def support_display(value: str, *, multiline: bool = False) -> str:
    # Mail clients linkify even text/plain. Break the punctuation itself, not
    # a list of known schemes/TLDs. Normalize Unicode DNS separators first.
    text = unicodedata.normalize("NFKC", value).replace("\u3002", ".")
    lines = []
    for line in text.splitlines():
        line = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in line)
        # A sentence-ending period followed by whitespace cannot join two labels.
        line = re.sub(r"\.(?=\S)", " [dot] ", line).translate(_SEPARATORS)
        lines.append(" ".join(line.split()))
    return ("\n" if multiline else " ").join(lines)
