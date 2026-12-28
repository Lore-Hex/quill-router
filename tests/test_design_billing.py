import pytest

from trusted_router.design_billing import JUICE_V1, juice_completed_charge


def receipt(prompt=894, completion=1200, images=0):
    return {
        "id": "gen_fixture",
        "external_reference": "operation_fixture",
        "client_user_id": "operation_fixture",
        "model": "juice-1",
        "object": "generation",
        "status": "completed",
        "assets": ["not-a-billing-counter"],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "images_generated": images,
        },
    }


def charge(row, version=JUICE_V1.version, hold=12_500_000):
    return juice_completed_charge(
        row,
        job_id="gen_fixture",
        operation_tag="operation_fixture",
        tariff_version=version,
        held_microdollars=hold,
    )


@pytest.mark.parametrize(
    ("counts", "billed", "total"),
    [
        ((894, 1200, 0), (894, 1200, 0), 47_526),
        ((0, 0, 0), (0, 0, 0), 0),
        ((1, 1, 1), (1, 1, 1), 480_047),
        ((99_999, 4, 21), (99_999, 1, 20), 12_499_989),
        ((2**53 - 1, 2**53 - 1, 2**53 - 1), (100_000, 0, 20), 12_500_000),
        ((0, 150_000, 20), (0, 100_000, 20), 11_400_000),
    ],
)
def test_frozen_juice_tariff(counts, billed, total):
    actual = charge(receipt(*counts))
    assert (actual.prompt_tokens, actual.completion_tokens, actual.images_generated) == counts
    assert (
        actual.billable_prompt_tokens,
        actual.billable_completion_tokens,
        actual.billable_images,
    ) == billed
    assert actual.microdollars == total <= JUICE_V1.hold == 12_500_000


@pytest.mark.parametrize(
    "field", ["id", "external_reference", "client_user_id", "model", "status", "object"]
)
def test_receipt_must_match_immutable_job(field):
    with pytest.raises(ValueError):
        charge({**receipt(), field: "wrong"})


@pytest.mark.parametrize("field", ["prompt_tokens", "completion_tokens", "images_generated"])
@pytest.mark.parametrize("bad", [None, False, True, "0", 1.5, -1, 2**53])
def test_ambiguous_receipt_never_computes_a_charge(field, bad):
    row = receipt()
    row["usage"][field] = bad
    with pytest.raises(ValueError):
        charge(row)
    del row["usage"][field]
    with pytest.raises(ValueError):
        charge(row)


@pytest.mark.parametrize(
    ("version", "hold"),
    [
        ("", 12_500_000),
        ("unknown", 12_500_000),
        (JUICE_V1.version, 0),
        (JUICE_V1.version, 12_500_001),
    ],
)
def test_exact_hold_and_frozen_version_required(version, hold):
    with pytest.raises(ValueError):
        charge(receipt(), version, hold)
