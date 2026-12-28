"""The brand v3 sheet loads only on pages switched on in nyte-brand-v3.json."""
import ast
import html
import os
import re
import unittest
from unittest import mock

import nyte_v2
from nyte_v2 import PAGES, render_nyte

SHEET = '/assets/nyte-v2/brand-v3.css?v='
# The TrustedRouter Pool API reference, which the NYTE Pool page must agree with.
POOL_REFERENCE = nyte_v2.HERE.parents[1] / "src/trusted_router/templates/public/pool_docs.html"


class BrandV3Tests(unittest.TestCase):
    def test_off_unless_listed(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}), mock.patch.object(nyte_v2, "BRAND_V3_PAGES", set()):
            self.assertNotIn(SHEET, render_nyte("home"))
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}), mock.patch.object(nyte_v2, "BRAND_V3_PAGES", {"reserved-terms"}):
            self.assertIn(SHEET, render_nyte("reserved-terms"))
            self.assertNotIn(SHEET, render_nyte("home"))

    def test_v3_pages_opt_out_of_automatic_dark_mode(self):
        meta = '<meta name="color-scheme" content="only light">'
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}), mock.patch.object(nyte_v2, "BRAND_V3_PAGES", set()):
            self.assertNotIn(meta, render_nyte("home"))
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            self.assertIn(meta, render_nyte("home"))

    def test_favicon_and_share_image_follow_the_switch(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}), mock.patch.object(nyte_v2, "BRAND_V3_PAGES", set()):
            page = render_nyte("home")
        self.assertNotIn('logos/favicon.svg', page)
        self.assertIn('/assets/og-new-york.png?v=', page)
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            page = render_nyte("home")
        self.assertIn('<link rel="icon" href="/assets/nyte-v2/logos/favicon.svg"', page)
        self.assertIn('/assets/og-v3-new-york.png?v=', page)

    def test_v3_home_has_hero_press_and_case_study_only(self):
        from nyte_v2 import load_markets
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            page = render_nyte("home")
            london = render_nyte("home", market=next(m for m in load_markets() if m["slug"] == "london"))
        self.assertIn('/assets/nyte-v2/home-v3.css?v=', page)
        self.assertIn('class="v3-band" preserveAspectRatio="none"', page)
        # Hero links to TrustedRouter, Confidential, Pool and Suppliers, each with its own click name.
        for link in ('href="https://trustedrouter.com/pricing?', 'data-cta="home_pricing"',
                     'data-cta="home_api_key"', 'href="/confidential" data-cta="home_confidential"',
                     'href="/pool" data-cta="home_pool"', 'href="/suppliers" data-cta="home_suppliers"', 'data-cta="api_key"'):
            self.assertIn(link, page)
        self.assertEqual(page.count('href="https://trustedrouter.com/console/api-keys?'), 2)
        # The deck stays in the header menu, not the hero.
        self.assertEqual(page.count('data-open="deck"'), 0)
        # The header keeps Start building; the walkthrough, counts and other sections are gone.
        self.assertIn('href="/confidential#start"', page)
        for gone in ('id="film"', 'data-catalog-models', 'v3-team-list', 'class="v3-cta closing"', '/assets/nyte-v2/press/'):
            self.assertNotIn(gone, page)
        # One press quote: Bloomberg, linking to its article, beside the case study.
        self.assertIn('href="https://www.bloomberg.com/', page)
        self.assertIn('NY Token Exchange is powered by TrustedRouter.', page)
        self.assertIn('href="https://trustedrouter.com/customers/robot-robot-human?', page)
        # analytics.js names hero clicks from a section class starting "hero".
        self.assertIn('<section class="hero-home v3-hero">', page)
        # City home pages build from the same body.
        self.assertIn('<section class="hero-home v3-hero">', london)
        self.assertNotIn('class="tag us"', london)

    def test_v3_confidential_keeps_hooks_and_rollback_body(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            page = render_nyte("api")
        self.assertIn('/assets/nyte-v2/api-v3.css?v=', page)
        self.assertGreater(page.index('/assets/nyte-v2/api-v3.css'), page.index(SHEET))
        self.assertIn('class="v3-band" preserveAspectRatio="none"', page)
        # The hero has copy only: no illustration.
        self.assertNotIn('aria-label="A request stops at a closed gate; the provider beyond stays empty"', page)
        for hook in ('data-evidence-profile="new-york"', 'data-evidence-style="v3"', 'data-live-attestation', 'data-live-services',
                     'data-live-caption', 'data-uptime-label="Uptime, last 24 hours"', 'data-live-prices', 'data-price-layout="table"',
                     'id="start"', 'id="place-faq"', 'data-place'):
            self.assertIn(hook, page)
        # Only the header and the phone menu's bottom button: the page body's one action is Get your API key.
        self.assertEqual(page.count('href="/confidential#start">Start building</a>'), 2)
        self.assertNotIn('data-open="deck"', page.split('<main', 1)[1].split('</main>', 1)[0])
        self.assertIn('<h2>Check the build yourself</h2>', page)
        self.assertIn('<h2>Models on Verified routes</h2>', page)
        # No time stamps; the Band sits above the footer, not under the hero.
        for stamp in ('data-live-checked', 'data-live-price-unit'):
            self.assertNotIn(stamp, page)
        # No press quote and no closing section.
        self.assertNotIn('semafor', page.lower())
        self.assertNotIn('class="v3-cta', page)
        # No photos or hand-drawn icons on the v3 page.
        for removed in ('ph-gondola', 'close-photo', 'class="ico"'):
            self.assertNotIn(removed, page)
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}), mock.patch.object(nyte_v2, "BRAND_V3_PAGES", set()):
            legacy = render_nyte("api")
        self.assertNotIn('api-v3.css', legacy)
        self.assertIn('ph-gondola', legacy)
        self.assertNotIn('data-evidence-style', legacy)

    def test_v3_buy_moves_only_the_side_notes(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            page = render_nyte("buy")
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}), mock.patch.object(nyte_v2, "BRAND_V3_PAGES", set()):
            legacy = render_nyte("buy")

        def main(html):
            return html.split('<main id="main">', 1)[1].split('</main>', 1)[0]

        def flow(html):
            return html.split('<div class="buy-workspace" id="buy-flow">', 1)[1].split('</noscript>', 1)[0]

        def words(html):
            return sorted(re.sub(r'<svg.*?</svg>|<[^>]+>', ' ', main(html), flags=re.S).split())

        # Rollback: off the list, the page keeps its aside, collapsed list and no v3 sheets.
        self.assertIn('<aside class="buy-brand" aria-label="About reserved tokens">', legacy)
        self.assertIn('<details class="buy-contract"><summary>What we’ll discuss</summary>', legacy)
        for v3_only in ('buy-v3.css', 'brand-v3.css', 'buy-stage', 'buy-about', 'v3-band'):
            self.assertNotIn(v3_only, legacy)
        # Brand v3: its sheet loads after brand-v3.css; the request flow is byte for byte the same.
        self.assertGreater(page.index('/assets/nyte-v2/buy-v3.css?v='), page.index(SHEET))
        self.assertEqual(flow(page), flow(legacy))
        # The side notes move below the yellow field word for word; the list is shown open.
        about = main(page).split('<section class="buy-about" aria-label="About reserved tokens">', 1)[1]
        for pattern in (r'<div class="buy-notes">.*?</p></div>', r'<dl>.*?</dl>', r'<p class="buy-fine">Card checkout.*?</p>'):
            self.assertIn(re.search(pattern, legacy, re.S)[0], about)
        self.assertIn('<div class="buy-contract"><h2 class="v3-label">What we’ll discuss</h2>', about)
        self.assertNotIn('<details', main(page))
        self.assertEqual(main(page).count('class="v3-band" preserveAspectRatio="none"'), 1)
        self.assertEqual(words(page), words(legacy))
        # analytics.js names positions from hero and closing classes; /buy has neither, so clicks stay "section".
        for markup in (main(page), main(legacy)):
            self.assertNotRegex(markup, r'class="hero|class="[^"]*\b(hero|closing|closing-copy|close-photo|cw-download)\b')

    def test_pool_page_shares_the_confidential_sheet_and_states_the_api_reference(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}):
            page = render_nyte("pool")
        # Its own body, laid out by the Confidential page's sheet, which loads after brand-v3.css.
        self.assertGreater(page.index('/assets/nyte-v2/api-v3.css?v='), page.index(SHEET))
        self.assertNotIn('pool-v3.css', page)
        self.assertNotIn('{{', page)
        self.assertEqual(page.count('class="v3-band" preserveAspectRatio="none"'), 1)
        self.assertIn('aria-label="Demand and supply lines meet at the exchange square"', page)
        self.assertIn('data-nyte-page="pool"', page)
        # brand-v3.css gives it every page rule the other rebuilt pages get (grid, type, buttons, header,
        # footer); without them its container is narrower than the sheet's full-bleed hero art expects.
        css = (nyte_v2.SOURCE / "brand-v3.css").read_text()
        rebuilt = [line for line in css.splitlines() if '[data-nyte-page="maple"]' in line]
        self.assertGreater(len(rebuilt), 10)
        for line in rebuilt:
            self.assertIn('[data-nyte-page="pool"]', line)
        # analytics.js names CTA positions from a class starting "hero" and from .closing.
        self.assertIn('<section class="hero-api">', page)
        self.assertIn('<section class="v3-cta closing">', page)
        for hook in ('id="start"', 'id="instant"', 'class="v3-code-copy"',
                     '"https://api.trustedrouter.com/api/beta/batches"'):
            self.assertIn(hook, page)
        self.assertEqual(page.count('href="/pool#start"'), 2)
        for path in ("/docs/pool", "/docs/pool/providers", "/console/pool", "/console/api-keys"):
            self.assertRegex(page, rf'href="https://trustedrouter\.com{re.escape(path)}\?')

    def test_pool_page_states_what_the_api_reference_states(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}):
            page = render_nyte("pool")
        text = html.unescape(re.sub(r"<[^>]+>", "", page))
        reference = html.unescape(re.sub(r"<[^>]+>", "", POOL_REFERENCE.read_text()))
        # Each pair: what the page says, and the API reference's words for the same rule.
        for on_page, in_reference in (
            ("a wait from 60 seconds to 28 days", "From 60 seconds to 28 days"),
            ("up to 50,000 per batch", "At most 50,000 requests per batch"),
            ("Higher bids are filled first", "higher bids are filled first"),
            # The auction price never exceeds a limit; the spot run after a missed deadline can.
            ("runs at the ordinary price, which can be above your bid", "which can be above your bid"),
            ('With "on_deadline": "cancel" it does not run and costs nothing', 'With "cancel" the open requests are not run and not charged'),
            ("at your max price with Pool Instant, unless a minute auction filled the request first",
             "for Pool Instant, at your max price, unless a minute auction filled the request first"),
            ("unless a minute auction fills the request first: then you pay that round’s price",
             "one that a minute auction fills first is charged at that round's price"),
            ("at least 10% above both the cheapest offer and the best bid other buyers have waiting",
             "at least 10% above the cheapest offer, and at least 10% above the highest max price among the other buyers' orders waiting"),
            ('an Instant batch must use "on_deadline": "spot"', 'an Instant batch must use "on_deadline": "spot"'),
            ("handled as an ordinary 60-second order", "handled as an ordinary 60 second order"),
            ("a second auction for the grade, with its own price each minute", "a second auction for the same grade, with its own price each minute"),
            ("If your API key has spend limits, the hold counts against them as well",
             "If the API key has spend limits (total, daily, weekly or monthly), the hold counts against them as well"),
            ("tries to match your batch at once, at your own max price", "tries to match your batch at once, at your own max price"),
            ("Pool tries to match your batch at once against providers with free capacity, in a match of its own. For that, your max price must be at least 10% above",
             "An Instant batch is matched only if your max_price is at least 10% above"),
            ("When your order is placed, its worst case at your limit is held from your credits", "for an encrypted one when its order is placed"),
            ("An “open” batch refuses thinking and reasoning settings", 'Thinking and reasoning settings are refused on "open" batches'),
            ("no provider, models, web search, orchestration tools or n above 1", "No provider, models, web search, orchestration tools, or n above 1"),
        ):
            self.assertIn(on_page, text)
            self.assertIn(in_reference, reference)
        # The share text claims nothing about total spend, which the spot run can raise.
        description = re.search(r'<meta name="description" content="([^"]*)"', page)[1]
        self.assertIn("never above a matched buyer’s limit", html.unescape(description))
        self.assertNotIn("never above your limit", html.unescape(description))

    def test_pool_example_is_the_batch_the_api_reference_describes(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}):
            page = render_nyte("pool")
        # What the copy button puts on the clipboard (nyte-v2/app.js): each .l line, no-break spaces as spaces.
        pre = re.search(r'aria-label="Python Pool batch"><pre>(.*?)</pre>', page, re.S)[1]
        lines = re.split(r'<span class="l(?: chg)?">', pre)[1:]
        code = "\n".join(html.unescape(re.sub(r"<[^>]+>", "", line)).replace("\xa0", " ").rstrip() for line in lines)
        tree = ast.parse(code, feature_version=(3, 10))
        post = next(node for node in ast.walk(tree) if isinstance(node, ast.Call) and any(k.arg == "json" for k in node.keywords))
        self.assertEqual(ast.literal_eval(post.args[0]), "https://api.trustedrouter.com/api/beta/batches")
        payload = ast.literal_eval(next(k.value for k in post.keywords if k.arg == "json"))
        reference = POOL_REFERENCE.read_text()
        self.assertIn(payload["endpoint"], reference)
        self.assertIn("The grade: advanced, professional, or efficient.", re.sub(r"<[^>]+>", "", reference))
        self.assertIn(payload["model"], {"advanced", "professional", "efficient"})
        for field in payload["pool"]:
            self.assertIn(f"<code>pool.{field}</code>", reference)
        self.assertRegex(payload["pool"]["max_price"], r"^\d+(\.\d+)?%$")
        self.assertRegex(payload["pool"]["finish_within"], r"^(\d+[smhd]|instant)$")
        self.assertTrue(payload["requests"])
        for item in payload["requests"]:
            self.assertEqual(set(item), {"custom_id", "body"})
            self.assertTrue(all(isinstance(m["content"], str) for m in item["body"]["messages"]))

    def test_pool_stays_on_v3_when_listed_as_old_brand(self):
        # It has no pre-v3 body: listing it in nyte-brand-v3.json must not break the build.
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}), \
                mock.patch.object(nyte_v2, "OLD_BRAND_PAGES", nyte_v2.OLD_BRAND_PAGES | {"pool"}), \
                mock.patch.object(nyte_v2, "BRAND_V3_PAGES", nyte_v2.BRAND_V3_PAGES - {"pool"}):
            page = render_nyte("pool")
        self.assertIn('/assets/nyte-v2/api-v3.css?v=', page)
        self.assertIn(SHEET, page)

    def test_listed_pages_exist(self):
        self.assertLessEqual(nyte_v2.OLD_BRAND_PAGES, set(PAGES))

    def test_new_pages_get_v3_by_default(self):
        self.assertEqual(nyte_v2.BRAND_V3_PAGES, set(PAGES) - nyte_v2.OLD_BRAND_PAGES)
        for page in ("home", "api", "cowork", "buy", "sup", "providers", "accelerator", "index", "reserved-terms", "manage"):
            self.assertIn(page, nyte_v2.BRAND_V3_PAGES)
        self.assertNotIn("media-kit", nyte_v2.BRAND_V3_PAGES)
        self.assertNotIn("deck", nyte_v2.BRAND_V3_PAGES)

    def test_preview_loads_it_last(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            page = render_nyte("buy")
        self.assertGreater(page.index(SHEET), page.index('/assets/nyte-v2/buy.css'))

    def test_v3_sell_pages_share_one_sheet_and_keep_rollback_bodies(self):
        bodies = {"sup": "hero-sell", "providers": "hero-prov", "accelerator": "hero-acc"}
        for name, hero in bodies.items():
            with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
                page = render_nyte(name)
            self.assertGreater(page.index('/assets/nyte-v2/sell-v3.css'), page.index(SHEET))
            self.assertIn('class="v3-band" preserveAspectRatio="none"', page)
            self.assertEqual(page.count('class="v3-band"'), 1)
            self.assertNotIn('{{', page)
            # analytics.js names CTA positions from a class starting "hero" and from .closing.
            self.assertIn(f'<section class="{hero} sv3-hero', page)
            for removed in ('class="ph ', 'close-photo', 'pv-lockup', 'var(--mint)', 'providers.css', 'accelerator.css'):
                self.assertNotIn(removed, page)
            with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": ""}), mock.patch.object(nyte_v2, "BRAND_V3_PAGES", set()):
                legacy = render_nyte(name)
            self.assertNotIn('sell-v3.css', legacy)
            self.assertNotIn('sv3-', legacy)
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            sup = render_nyte("sup")
        self.assertIn('id="open-stack"', sup)
        self.assertIn('<section class="v3-cta sv3-cta closing">', sup)
        self.assertEqual(sup.count('<details'), 6)
        self.assertEqual(sup.count('<details open>'), 1)
        # Centred Cream heroes with no listing card or illustration on Suppliers and the accelerator.
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            accelerator = render_nyte("accelerator")
        for page in (sup, accelerator):
            self.assertIn('sv3-hero sv3-hero-c">', page)
            self.assertNotIn('v3-illustration', page)
        self.assertNotIn('The supplier listing above is illustrative.', sup)
        self.assertIn('<section class="v3-cta sv3-cta accelerator-call">', accelerator)
        self.assertEqual(sup.count('class="sv3-ladder"'), 4)
        self.assertIn('<time datetime=', sup)
        self.assertEqual(sup.count('class="idx-change '), 5)


if __name__ == "__main__":
    unittest.main()
