from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit

SEO_TITLE_MAX_LENGTH = 60
SEO_DESCRIPTION_MIN_LENGTH = 120
SEO_DESCRIPTION_MAX_LENGTH = 160


def provider_link_rel(url: str | None, blank: bool = False) -> str:
    """Only external web destinations in provider resource slots get nofollow."""
    rel = "noopener noreferrer" if blank else "noopener"
    if not url:
        return rel
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return rel
    if not host or parts.scheme not in {"", "http", "https"}:
        return rel
    domains = (
        "trustedrouter.com", "quillrouter.com", "allyrouter.com", "uptimerouter.com",
        "nytex.com", "nytokenexchange.com", "thetokenexchange.com",
    )
    if any(host == domain or host.endswith("." + domain) for domain in domains):
        return rel
    if host in {"github.com", "raw.githubusercontent.com"} and (
        parts.path.strip("/").split("/", 1)[0].lower() == "lore-hex"
    ):
        return rel
    return f"nofollow {rel}"


# Left off the end of cut text, so "..." never follows a period ("....") or a
# dangling comma, colon, semicolon, bar or hyphen.
_CUT_TRAILING_PUNCTUATION = " ,:;|-."


def truncate_seo_text(value: str, max_length: int, *, min_length: int = 0) -> str:
    normalized = " ".join(value.split())
    if len(normalized) <= max_length:
        return normalized
    cutoff = max_length - 3
    shortened = normalized[:cutoff].rsplit(" ", 1)[0].rstrip(_CUT_TRAILING_PUNCTUATION)
    # A word boundary that would leave the text short of min_length (one very
    # long token) gives way to a cut inside the word, which drops trailing
    # punctuation too unless that would fall short of min_length again.
    if not shortened or len(shortened) + 3 < min_length:
        in_word = normalized[:cutoff].rstrip()
        stripped = in_word.rstrip(_CUT_TRAILING_PUNCTUATION)
        shortened = stripped if stripped and len(stripped) + 3 >= min_length else in_word
    return f"{shortened}..."


def fit_seo_description(
    core: str | Sequence[str],
    *tails: str,
    fallback: str | Sequence[str] = (),
    min_length: int = SEO_DESCRIPTION_MIN_LENGTH,
    max_length: int = SEO_DESCRIPTION_MAX_LENGTH,
) -> str:
    """Fit a meta description built from catalog data into [min_length, max_length].

    `core` is the page's own sentence, or several phrasings of it in order of
    preference, usually richest first. The first phrasing already in range is used.
    Otherwise the longest phrasing that fits is padded with `tails`: optional,
    accurate sentences appended in order while the text is still too short.
    If every phrasing is too long, `fallback` phrasings are fitted the same way
    instead; callers give phrasings that leave out the model or provider name, so
    a name too long for any phrasing is dropped whole rather than cut. Without a
    fallback, the shortest phrasing is cut on a word boundary as a last resort.

    That makes the bound hold for any data when the caller keeps two rules:
    each tail is at most max_length - min_length characters, so it always fits
    while the text is short, and the plainest phrasing plus the tails reach
    min_length with every data value empty. A ladder of phrasings whose fixed
    words shrink by at most max_length - min_length at a time also always
    lands in range. Each caller's tests drive it with adversarial values.
    """
    phrasings = [" ".join(phrasing.split()) for phrasing in ((core,) if isinstance(core, str) else core)]
    if not phrasings:
        raise ValueError("fit_seo_description needs at least one core phrasing")
    for phrasing in phrasings:
        if min_length <= len(phrasing) <= max_length:
            return phrasing
    fitting = [phrasing for phrasing in phrasings if len(phrasing) <= max_length]
    if not fitting:
        if fallback:
            return fit_seo_description(fallback, *tails, min_length=min_length, max_length=max_length)
        return truncate_seo_text(min(phrasings, key=len), max_length, min_length=min_length)
    text = max(fitting, key=len)
    skipped: list[str] = []
    for tail in (" ".join(tail.split()) for tail in tails):
        if len(text) >= min_length:
            break
        candidate = f"{text} {tail}".strip()
        if len(candidate) <= max_length:
            text = candidate
        else:
            skipped.append(tail)
    if len(text) >= min_length or not skipped:
        return text
    # A tail longer than the rules allow did not fit: cut instead of falling short.
    return truncate_seo_text(" ".join((text, *skipped)), max_length, min_length=min_length)


def seo_title(value: str) -> str:
    """Return one search title with at most one optional brand suffix."""
    brand = " | TrustedRouter"
    base = " ".join(value.split())
    had_brand_suffix = base.endswith(brand)
    while base.endswith(brand):
        base = base[: -len(brand)].rstrip()
    # No suffix when the title has its own " | " part or already names the
    # product ("TrustedRouter API Docs | TrustedRouter" would repeat it).
    if (not had_brand_suffix and " | " in base) or brand.removeprefix(" | ") in base:
        return truncate_seo_text(base, SEO_TITLE_MAX_LENGTH)
    branded = f"{base}{brand}"
    if len(branded) <= SEO_TITLE_MAX_LENGTH:
        return branded
    if len(base) <= SEO_TITLE_MAX_LENGTH:
        return base
    return truncate_seo_text(base, SEO_TITLE_MAX_LENGTH)


def seo_meta_description(value: str) -> str:
    return truncate_seo_text(value, SEO_DESCRIPTION_MAX_LENGTH)
