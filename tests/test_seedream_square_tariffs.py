import pytest

from scripts.pricing.providers import byteplus

PRO = "dola-seedream-5-0-pro-260628"
FLASH = "dola-seedream-5-0-flash-260915"
TABLE = """## Image generation models
### Pricing
|Model ID |Input image |Output image |
|---|---|---|
|`dola-seedream-5-0-pro-260628` |Free |* Single-image generation:<br><br>   * P ≤ 2.61 million (1.5K or lower): $0.045<br><br>   * P > 2.61 million (higher than 1.5K): $0.09<br><br>* Layer decomposition:<br><br>$0.045 |
|`dola-seedream-5-0-flash-260915` |Free |$0.018 |
"""


_UNBULLETED = (
    TABLE.replace("* Single-image generation:<br><br>   ", r"Single\-image generation:<br><br><br>")
    .replace("* Layer decomposition:", "   Layer decomposition:")
    .replace("P >", r"P \>")
)


# The page of 2026-12-26: cells are wrapped in line breaks, and an EU section
# at the end repeats the heading one level down with other prices.
_DECEMBER_26 = r"""## Image generation models

### Pricing

|Model ID |<br>Input image<br> |<br>Output image<br> |
|---|---|---|
|`dola-seedream-5-0-pro-260628` |<br>First image: Free<br><br><br><br>From the second image: $0.003<br><br><br>> <br>Pricing varies by image generation scenario.<br> |<br>Single\-image generation:<br><br><br><br>* <br>P ≤ 2.61 million (1.5K or lower): $0.0450<br><br><br>* <br>P \> 2.61 million (higher than 1.5K): $0.0900<br><br><br>   <br>   Layer decomposition:<br>   <br><br>* <br>P ≤ 2.61 million (1.5K or lower): $0.0225<br><br><br>* <br>P \> 2.61 million (higher than 1.5K): $0.0450<br> |
|`dola-seedream-5-0-flash-260915` |<br>Free<br> |<br>$0.0180<br> |

### Billing rules

## EU region pricing

### Image generation models

|Model ID |<br>Input image<br> |<br>Output image<br> |
|---|---|---|
|`dola-seedream-5-0-flash-260915` |<br>Free<br> |<br>$0.035<br> |
"""


@pytest.mark.parametrize("table", [TABLE, _UNBULLETED, _DECEMBER_26])
def test_prices_are_for_one_square_output_not_input_or_layers(table):
    assert byteplus.square_image_price(table, PRO) == 90_000
    assert byteplus.square_image_price(table, FLASH) == 18_000


@pytest.mark.parametrize("bad", [
    _UNBULLETED.replace("Layer decomposition:", "Edits:"),
    _UNBULLETED.replace("$0.09", "$0.09 or $0.045"),
    _UNBULLETED.replace("Layer decomposition:", "Layer decomposition:<br><br>Layer decomposition:"),
    _UNBULLETED.replace("higher than 1.5K", "up to 1.5K"),
    TABLE.replace("Output image", "Per million pixels"), TABLE.replace("$0.09", "$0.09/$0.07"),
    TABLE.replace("higher than 1.5K", "up to 1.5K"), TABLE.replace("2.61 million", "5.00 million"),
    TABLE.replace("Single-image generation:", "Edits:"), TABLE + TABLE,
    _DECEMBER_26.replace("Layer decomposition:", "Edits:"),
    _DECEMBER_26.replace("$0.0900", "$0.0900<br>P \\> 9 million: $0.2"),
    _DECEMBER_26.replace("$0.0900", "$0.0900/$0.07"),
    _DECEMBER_26.replace("P \\> 2.61 million (higher than 1.5K): $0.0900", "P \\> 2.61 million (up to 1.5K): $0.0900"),
    _DECEMBER_26.replace("## Image generation models", "## Images", 1),
])
def test_wrong_unit_or_pixel_bracket_fails_closed(bad):
    with pytest.raises(RuntimeError):
        byteplus.square_image_price(bad, PRO)


_SECOND_TABLE = """|Model |Input image |Output image |
|---|---|---|
|`dola-seedream-5-0-flash-260915` |Free |$0.035 |
"""
_NO_FLASH = TABLE.replace("|`dola-seedream-5-0-flash-260915` |Free |$0.018 |\n", "")


@pytest.mark.parametrize("bad", [
    # A row that does not close its last cell would lose the price's last digit or a footnote mark.
    TABLE.replace("|$0.018 |", "|$0.018"),
    TABLE.replace("|$0.018 |", "|$0.018*"),
    # Another table must not supply the price, in this section or after a larger heading.
    _NO_FLASH + "\n### Batch pricing\n" + _SECOND_TABLE,
    _NO_FLASH + "\n# EU region pricing\n### Image generation models\n" + _SECOND_TABLE,
])
def test_a_price_comes_only_from_a_whole_row_of_the_one_image_table(bad):
    assert "dola-seedream-5-0-flash-260915" in bad
    with pytest.raises(RuntimeError):
        byteplus.square_image_price(bad, FLASH)
