"""Content-free, versioned native design billing. Do not settle through video pricing."""

import os
from collections.abc import Mapping
from dataclasses import dataclass

MODEL = "magicpath/juice-1"
PROVIDER = "juice"
ENDPOINT = MODEL + "@juice/prepaid"
ROUTE = "designs"


def purchases_enabled() -> bool:
    return os.environ.get("TR_JUICE_DESIGNS_ENABLED") == "1"


@dataclass(frozen=True)
class DesignTariff:
    version: str
    prompt_microdollars: int
    completion_microdollars: int
    image_microdollars: int
    token_limit: int
    image_limit: int

    @property
    def hold(self) -> int:
        return (
            self.token_limit * max(self.prompt_microdollars, self.completion_microdollars)
            + self.image_limit * self.image_microdollars
        )


# Persist this version at authorization. New rates get a new version; never
# edit the terms under an existing version, including its allocation order.
JUICE_V1 = DesignTariff("juice-1:retail-v1", 29, 18, 480_000, 100_000, 20)


def public_pricing() -> dict[str, str]:
    from trusted_router.money import microdollars_to_decimal

    return {
        field: microdollars_to_decimal(rate)
        for field, rate in (
            ("prompt", JUICE_V1.prompt_microdollars),
            ("completion", JUICE_V1.completion_microdollars),
            ("image", JUICE_V1.image_microdollars),
        )
    }


@dataclass(frozen=True)
class DesignCharge:
    prompt_tokens: int
    completion_tokens: int
    images_generated: int
    billable_prompt_tokens: int
    billable_completion_tokens: int
    billable_images: int
    microdollars: int


def _count(usage: Mapping[str, object], field: str) -> int:
    value = usage.get(field)
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError(f"Invalid Juice usage: {field}")
    return value


def juice_completed_charge(
    receipt: Mapping[str, object],
    *,
    job_id: str,
    operation_tag: str,
    tariff_version: str,
    held_microdollars: int,
) -> DesignCharge:
    """The ID, tag, version and hold must come from the authenticated durable job, not the caller."""
    if (
        tariff_version != JUICE_V1.version
        or type(held_microdollars) is not int
        or held_microdollars != JUICE_V1.hold
    ):
        raise ValueError("Missing or mismatched Juice reservation")
    if (
        not job_id
        or not operation_tag
        or any(
            receipt.get(key) != expected
            for key, expected in (
                ("id", job_id),
                ("object", "generation"),
                ("model", "juice-1"),
                ("status", "completed"),
                ("external_reference", operation_tag),
                ("client_user_id", operation_tag),
            )
        )
    ):
        raise ValueError("Juice receipt not completed for this job")
    usage = receipt.get("usage")
    if not isinstance(usage, Mapping):
        raise ValueError("Missing Juice usage")
    prompt = _count(usage, "prompt_tokens")
    completion = _count(usage, "completion_tokens")
    images = _count(usage, "images_generated")
    billed_prompt = min(prompt, JUICE_V1.token_limit)
    billed_completion = min(completion, JUICE_V1.token_limit - billed_prompt)
    billed_images = min(images, JUICE_V1.image_limit)
    cost = (
        billed_prompt * JUICE_V1.prompt_microdollars
        + billed_completion * JUICE_V1.completion_microdollars
        + billed_images * JUICE_V1.image_microdollars
    )
    return DesignCharge(
        prompt, completion, images, billed_prompt, billed_completion, billed_images, cost
    )
