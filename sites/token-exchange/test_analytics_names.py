"""Every NYTE link and button carries an analytics name (docs/analytics/nyte-site.md).

A click is only recorded when the element has a data-cta name, so an unnamed link is
invisible in Axiom. Controls that only change the page in place (menus, tabs, copy,
close, steppers) are exempt, either by the shared classes below or by data-no-cta."""
import re
import unittest
from html.parser import HTMLParser

from nyte_v2 import PAGES, render_nyte
from token_index_page import render_token_index

# Same pattern the server accepts for cta (src/trusted_router/exchange_analytics.py SLUG_PATTERN).
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
# Shared page controls: skip link, phone menu, menu groups, back to top, code tools, market rail arrows.
CONTROL_CLASSES = {"skip", "menu-btn", "nav-toggle", "back-to-top", "code-next", "v3-code-copy", "geo-prev", "geo-next"}
# Pages whose body is being redesigned in an open pull request. Their header, footer and
# dialogs are checked now; remove a page from this set when its redesign names the body.
BODY_PENDING = {"home", "api"}


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.main = 0
        self.footer = 0
        self.found = []

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.main += 1
        if tag == "footer":
            self.footer += 1
        if tag in ("a", "button"):
            self.found.append((tag, dict(attrs), self.main > 0, self.footer > 0))

    def handle_endtag(self, tag):
        if tag == "main":
            self.main -= 1
        if tag == "footer":
            self.footer -= 1


def is_control(attrs: dict) -> bool:
    return ("data-no-cta" in attrs or "data-close" in attrs or attrs.get("role") == "tab"
            or bool(CONTROL_CLASSES & set((attrs.get("class") or "").split())))


def built_pages():
    # The media kit is its own static page without the analytics script; the deck is an anchor.
    return [page for page, entry in PAGES.items() if entry.get("builder") not in {"press", "anchor"}]


def render(page: str) -> str:
    return render_token_index() if PAGES[page].get("builder") == "index" else render_nyte(page)


class AnalyticsNameTests(unittest.TestCase):
    def test_every_link_and_button_is_named(self):
        for page in built_pages():
            parser = Links()
            parser.feed(render(page))
            for tag, attrs, in_main, _ in parser.found:
                if is_control(attrs) or (page in BODY_PENDING and in_main):
                    continue
                label = attrs.get("href") or attrs.get("id") or attrs.get("class") or ""
                with self.subTest(page=page, element=f"<{tag}> {label[:80]}"):
                    self.assertIn("data-cta", attrs, "Give it a data-cta name, or data-no-cta if it only changes the page in place")
                    self.assertRegex(attrs["data-cta"], NAME)

    def test_footer_names_start_with_footer(self):
        parser = Links()
        parser.feed(render_nyte("cowork"))
        names = [attrs["data-cta"] for _, attrs, _, in_footer in parser.found if in_footer and "data-cta" in attrs]
        self.assertGreater(len(names), 10)
        for name in names:
            self.assertTrue(name.startswith("footer_"), name)


if __name__ == "__main__":
    unittest.main()
