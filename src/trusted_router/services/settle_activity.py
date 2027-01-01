"""What an async-v1 settle says of its request beside what it used
(docs/design/async-settle-activity.md).

Its body has always said what to charge and nothing else, so the rows made of it
named no app, no client, no time and no real finish reason. The gateway can say
them in one more member, `activity`. It prices nothing, and neither the ticket
nor the terminal's hash covers it: a settle that comes again is the same settle
whatever it says here, and the first one's is kept.

It is refused whole when any of it is not as below, like the rest of the body,
and the gateway then sends it again without this. The edge reads the same rules
(fastpath/internal/asyncsettle/activity.go).
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from trusted_router.request_attribution import (
    MAX_APP_CHARS,
    MAX_CATEGORIES,
    MAX_CATEGORY_CHARS,
    MAX_SESSION_CHARS,
    MAX_USER_CHARS,
    valid_referer,
)
from trusted_router.schemas import GatewayClientContext

# A day. No request lasts so long, and a time past it would move the row's own.
MOST_MILLISECONDS = 86_400_000
Milliseconds = Annotated[int, Field(ge=1, le=MOST_MILLISECONDS)]


class SettleActivity(BaseModel):
    # The older wire takes the space off a text's ends before it looks at it, and
    # an address can be one with that space and none without.
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    v: int = Field(ge=1, le=1)
    app: str = Field(min_length=1, max_length=MAX_APP_CHARS)
    finish_reason: str = Field(pattern=r"^[!-~]{1,64}$")
    elapsed_ms: Milliseconds
    first_token_ms: Milliseconds | None = None
    # Traffic of our own monitor's, which the older wire says in its metadata.
    synthetic: bool = False
    user: str | None = Field(default=None, max_length=MAX_USER_CHARS)
    session_id: str | None = Field(default=None, max_length=MAX_SESSION_CHARS)
    http_referer: str | None = None
    app_categories: list[
        Annotated[str, Field(max_length=MAX_CATEGORY_CHARS, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]
    ] = Field(default_factory=list, max_length=MAX_CATEGORIES)
    gateway_request_id: str | None = Field(default=None, pattern=r"^rlog_[0-9a-f]{32}$")
    client: GatewayClientContext | None = None

    @field_validator("http_referer")
    @classmethod
    def _is_a_web_address(cls, value: str | None) -> str | None:
        """As on the older wire, which drops any other text: it may be anything."""
        return valid_referer(value)

    def settle_fields(self) -> dict[str, Any]:
        """It in the older wire's names, for the row that both are made into
        (storage_models.Generation.from_settle_body)."""
        said: dict[str, Any] = {
            "app": self.app, "finish_reason": self.finish_reason, "elapsed_seconds": self.elapsed_ms / 1000,
        }
        if self.first_token_ms is not None:
            said["first_token_seconds"] = self.first_token_ms / 1000
        if self.synthetic:
            said["metadata"] = {"trustedrouter_synthetic": True}
        for name in ("user", "session_id", "http_referer", "gateway_request_id"):
            if (value := getattr(self, name)) is not None:
                said[name] = value
        if self.app_categories:
            said["app_categories"] = list(self.app_categories)
        if self.client is not None:
            said["client"] = self.client.model_dump(exclude_none=True)
        return said


def parse_activity(value: Any) -> SettleActivity:
    """Strictly: a number that comes as a text, or a yes as a 1, is not taken."""
    client = value.get("client") if isinstance(value, dict) else None
    if isinstance(client, dict) and type(client.get("v")) in (bool, float):
        raise ValueError("client version")  # which a Literal[1] takes, being equal to it
    return SettleActivity.model_validate_json(json.dumps(value), strict=True)
