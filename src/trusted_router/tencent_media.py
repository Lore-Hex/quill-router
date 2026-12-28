"""Qualified TokenHub products, distinct from vendor-direct model IDs.

The gateway constrains each model to one tested output profile. Limits are
reservation bounds; charges use actual reported TokenHub units.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Product:
    name: str
    resolution: str
    limit: int
    seconds: int = 0
    source_image: bool = False


RATE = 1_600_000
MUREKA = "tencent/mureka-music-v9.5"
INSTRUMENTAL_MICROS = 150_000
HIDREAM_EDIT = "tencent/hidream-image-o1-1.5-edit"
KLING_LONG = "tencent/kling-image-v4-long"
VIDEO = {
    "tencent/kling-video-v4": Product("Kling Video 4", "720p", 294375, 3),
    "tencent/kling-video-v4-flash": Product("Kling Video 4 Flash", "720p", 176250, 3),
    "tencent/kling-video-v4.5-preview": Product("Kling Video 4.5 Preview", "480p", 123750, 3),
    "tencent/minimax-video-h3-highspeed": Product("MiniMax H3 Highspeed", "480p", 100000, 4),
    "tencent/minimax-video-h3-lite": Product("MiniMax H3 Lite", "480p", 62500, 4),
    "tencent/pixverse-video-v6.0-max": Product("PixVerse V6 Max", "360p", 16667, 1),
    "tencent/pixverse-video-v7": Product("PixVerse V7", "480p", 66669, 3),
    "tencent/vidu-video-q3-pro": Product("Vidu Q3 Pro", "540p", 28125, 1),
    "tencent/vidu-video-q3-turbo": Product("Vidu Q3 Turbo", "540p", 21875, 1),
    "tencent/vidu-video-q3": Product("Vidu Q3", "540p", 65625, 3, source_image=True),
    "tencent/vidu-video-q4-preview": Product("Vidu Q4 Preview", "540p", 90000, 3, source_image=True),
    "tencent/wand-vega-video-1.0-lite": Product("WAND Vega 1.0 lite", "480p", 114250, 4),
    "tencent/wand-vega-video-1.0-rtc": Product("WAND Vega 1.0 RTC", "480p", 125000, 4),
    "tencent/wand-vega-video-1.5-lite": Product("WAND Vega 1.5 lite", "480p", 112500, 4),
    "tencent/wand-vega-video-1.8-flash": Product("WAND Vega 1.8 flash", "480p", 112500, 4),
    "tencent/wand-vega-video-1.8-flash-hw": Product("WAND Vega 1.8 flash hw", "480p", 112500, 4),
    "tencent/wand-vega-video-1.8-flash-hwp": Product("WAND Vega 1.8 flash hwp", "480p", 153000, 4),
    "tencent/wand-vega-motion-1.0-lite": Product("WAND Vega Motion 1.0 Lite", "1080p", 500000, 10),
}
IMAGE = {
    "tencent/hidream-image-o1-1.5": Product("HiDream O1 1.5", "2K", 50000),
    "tencent/hidream-image-o1-1.5-edit": Product("HiDream O1 1.5 Edit", "2K", 62500, source_image=True),
    "tencent/minimax-image-h3": Product("MiniMax Image H3", "1K", 65536),
    "tencent/minimax-image-h3-highspeed": Product("MiniMax Image H3 Highspeed", "1K", 65536),
    "tencent/kling-image-v4": Product("Kling Image V4", "2K", 39375),
    "tencent/kling-image-v4-long": Product("Kling Image V4 Long", "1K", 343125),
    "tencent/wand-vega-image-2.0-flash": Product("WAND Vega Image 2.0 Flash", "1K", 65536),
}
METERED = IMAGE | VIDEO
