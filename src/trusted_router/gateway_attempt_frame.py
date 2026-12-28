"""Content-free GCP gateway attempt frames; never log unvalidated input."""
from __future__ import annotations

import time
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

EVENT = "growth.gateway_attempt_v1"
HASH = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)]
ROUTE = Literal["/v1/chat/completions", "/v1/responses", "/v1/messages",
                "/v1/embeddings", "/v1/images/generations", "/v1/audio/speech"]


class AttemptFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    attempt_id: HASH
    stage: Literal["start", "end"]
    route: ROUTE
    at_ms: Annotated[int, Field(ge=1, le=4_102_444_800_000)]
    workspace_fingerprint: HASH | Literal[""]
    marketing_workspace_fingerprint: HASH | Literal[""]
    credential_fingerprint: HASH | Literal[""]
    http_status: Annotated[int, Field(ge=0, le=599)]
    elapsed_ms: Annotated[int, Field(ge=0, le=86_400_000)]

    @model_validator(mode="after")
    def validate_shape(self) -> Self:
        if bool(self.workspace_fingerprint) != bool(self.marketing_workspace_fingerprint):
            raise ValueError("incomplete workspace fingerprints")
        if 0 < self.http_status < 100:
            raise ValueError("invalid HTTP status")
        if self.stage == "start" and (self.http_status or self.elapsed_ms or self.workspace_fingerprint):
            raise ValueError("unexpected terminal fields on start")
        return self


class DeliveryReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: HASH
    observed: Annotated[int, Field(ge=0, le=2**63 - 1)]
    delivered: Annotated[int, Field(ge=0, le=2**63 - 1)]
    lost: Annotated[int, Field(ge=0, le=2**63 - 1)]


class AttemptBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    frames: Annotated[list[AttemptFrame], Field(max_length=128)]
    report: DeliveryReport | None = None

    def fresh(self) -> bool:
        now = int(time.time() * 1000)
        return bool(self.frames or self.report) and all(now - 600_000 <= row.at_ms <= now + 30_000 for row in self.frames)
