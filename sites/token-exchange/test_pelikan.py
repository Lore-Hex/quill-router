import re
import unittest

from nyte_v2 import SOURCE, load_markets, render_nyte


class PelikanFonts(unittest.TestCase):
    def test_nyte_and_tr_use_the_same_eight_private_origin_objects(self):
        root = SOURCE.parents[2]
        tr = root / "src/trusted_router"
        ny_css = (SOURCE / "fonts.css").read_text()
        tr_css = (tr / "static/fonts/pelikan.css").read_text()
        pattern = r'src: url\("(/static/fonts/pelikan-v1/[A-Za-z-]+\.woff2)"\)'
        paths = set(re.findall(pattern, ny_css))
        self.assertEqual(len(paths), 8)
        self.assertEqual(paths, set(re.findall(pattern, tr_css)))
        preload = "/static/fonts/pelikan-v1/ABCPelikanVariable.woff2"
        for css in (ny_css, tr_css):
            self.assertEqual(css.count("@font-face"), css.count("font-display: swap;"))
            self.assertEqual(set(re.findall(r'font-family: "([^"]+)";', css)),
                             {"ABC Pelikan", "ABC Pelikan Mono", "ABC Pelikan Condensed"})
        for name in ("auth/_base", "public/_base", "console/_layout", "homepage/index"):
            template = (tr / f"templates/{name}.html").read_text()
            self.assertIn(f'href="{preload}" as="font" type="font/woff2" crossorigin', template)
            self.assertIn('href="/static/fonts/pelikan.css?', template)
        self.assertIn(f'href="{preload}"', render_nyte("home"))
        city = next(m for m in load_markets() if m["slug"] == "london")
        self.assertNotIn(preload, render_nyte("home", market=city))
