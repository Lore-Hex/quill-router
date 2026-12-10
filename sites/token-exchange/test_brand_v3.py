"""The brand v3 sheet loads only on pages switched on in nyte-brand-v3.json."""
import os
import re
import unittest
from unittest import mock

import nyte_v2
from nyte_v2 import PAGES, render_nyte

SHEET = '/assets/nyte-v2/brand-v3.css?v='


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

    def test_v3_home_keeps_actions_and_city_workloads(self):
        from nyte_v2 import load_markets
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            page = render_nyte("home")
            london = render_nyte("home", market=next(m for m in load_markets() if m["slug"] == "london"))
        self.assertIn('/assets/nyte-v2/home-v3.css?v=', page)
        self.assertIn('class="v3-band" preserveAspectRatio="none"', page)
        for hook in ('id="film"', 'id="filmVid"', 'id="filmPlay"', 'href="/buy"', 'href="/confidential#start"', 'data-catalog-models', 'data-catalog-providers'):
            self.assertIn(hook, page)
        self.assertEqual(page.count('data-open="deck"'), 2)
        # Press quotes name the publication with its logo, as on the live page.
        for logo in ('the-information', 'semafor'):
            self.assertIn(f'/assets/nyte-v2/press/{logo}-light.png', page)
        # The newest story leads the press row, and every story links to its article.
        self.assertIn('/assets/nyte-v2/press/venturebeat.svg', page)
        for url in ('https://venturebeat.com/', 'https://www.theinformation.com/', 'https://www.bloomberg.com/', 'https://semafor.com/'):
            self.assertIn(f'href="{url}', page)
        # analytics.js names CTA positions from these classes (hero: class starting "hero", close: .closing).
        self.assertIn('<section class="hero-home v3-hero">', page)
        self.assertIn('<section class="v3-cta closing">', page)
        self.assertIn('<ol class="v3-team-list">', london)
        self.assertNotIn('<div class="card">', london)
        self.assertNotIn('class="tag us"', london)

    def test_v3_confidential_keeps_hooks_and_rollback_body(self):
        with mock.patch.dict(os.environ, {"NYTE_BRAND_V3_PREVIEW": "1"}):
            page = render_nyte("api")
        self.assertIn('/assets/nyte-v2/api-v3.css?v=', page)
        self.assertGreater(page.index('/assets/nyte-v2/api-v3.css'), page.index(SHEET))
        self.assertIn('class="v3-band" preserveAspectRatio="none"', page)
        self.assertIn('aria-label="A request stops at a closed gate; the provider beyond stays empty"', page)
        for hook in ('data-evidence-profile="new-york"', 'data-evidence-style="v3"', 'data-live-attestation', 'data-live-services',
                     'data-live-caption', 'data-uptime-label="Uptime, last 24 hours"', 'data-live-checked', 'data-live-prices', 'data-price-layout="table"',
                     'data-live-price-unit', 'id="start"', 'id="place-faq"', 'data-place', 'data-us-only', 'data-open="deck"'):
            self.assertIn(hook, page)
        # Header, the phone menu's bottom button, and the page's own quick start link.
        self.assertEqual(page.count('href="/confidential#start">Start building</a>'), 4)
        self.assertIn('<p class="ev-intro">See for yourself what’s running, and whether it’s up.</p>', page)
        self.assertIn('<h3>What’s running</h3>', page)
        self.assertEqual(page.count('data-live-checked'), 1)
        self.assertIn('alt="Semafor" src="/assets/nyte-v2/press/semafor-light.png"', page)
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
        # The figures it states are the API reference's.
        reference = (nyte_v2.HERE.parents[1] / "src/trusted_router/templates/public/pool_docs.html").read_text()
        for figure in ("From 60 seconds to 28 days", "At most 50,000 requests per batch", "at least 10% above the cheapest offer"):
            self.assertIn(figure, reference)
        for figure in ("a wait from 60 seconds to 28 days", "up to 50,000 per batch", "at least 10% above both the cheapest offer"):
            self.assertIn(figure, page)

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
