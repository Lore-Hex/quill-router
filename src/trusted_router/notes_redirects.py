"""Note slugs that are served as redirects instead of published pages.

Single source of truth for both the ``/notes/{slug}`` route and the notes
builder (``scripts/notes/build.py``), which leaves these slugs out of the
published pages, the archive listing and ``/sitemap-notes.xml``. A sitemap
must only list canonical 200 pages; a redirect there shows up in Search
Console as "Page with redirect".

The builder loads this file by path in a bare CI job, so keep it free of
imports.
"""

NOTE_REDIRECTS: dict[str, str] = {
    "openrouter-minimax-prompt-notice": "/openrouter",
}
