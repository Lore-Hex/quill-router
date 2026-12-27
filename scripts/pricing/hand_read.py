"""Audio prices that a person reads, because their pages refuse our runners.

These pages answer 403 to GitHub's runners, and the providers publish no price
API. A person read them on 2026-12-26 and found the committed prices. Until
its date a refused read keeps those prices and counts as a refresh. After it
the source is held, and reported like every other stuck price list: read the
page again, correct the prices if they moved, and set the next date.
"""

from __future__ import annotations

from datetime import date

import requests

READ_AGAIN_BY = {"elevenlabs": date(2027, 1, 25), "microsoft": date(2027, 1, 25)}


def hand_read(source: str, exc: Exception, today: date) -> bool:
    refused = isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 403
    return refused and today < READ_AGAIN_BY.get(source, date.min)
