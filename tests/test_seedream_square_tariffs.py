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


@pytest.mark.parametrize("table", [TABLE, _UNBULLETED])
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
])
def test_wrong_unit_or_pixel_bracket_fails_closed(bad):
    with pytest.raises(RuntimeError):
        byteplus.square_image_price(bad, PRO)
