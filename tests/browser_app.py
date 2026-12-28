"""The app that the browser specs drive (playwright.config.js).

It sells the frozen catalog, whose manifests have dates like any others: judged
by the real clock their routes would be withdrawn two weeks after the copy was
made. So their freshness is judged as the rest of the suite judges it.
"""

import os

os.environ.setdefault("TR_TEST_CATALOG", "frozen")

import tests.catalog_freshness_freeze  # noqa: E402,F401 - before the app is built
from trusted_router.main import app  # noqa: E402
from trusted_router.routes import public  # noqa: E402

# Half of visitors get the skyline hero. The specs get the current one at "/", so none of
# them passes or fails by the draw; /?show=skyline has the other.
public.skyline_hero_shown = lambda _fingerprint: False

__all__ = ["app"]
