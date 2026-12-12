"""
Offline tests for agent/vision.py — image downscaling and content-block format.

No API keys, no FreeCAD, no network.
"""

import base64
import io

import pytest
from langchain_core.messages import HumanMessage

from agent import vision


def _png(size: tuple[int, int] = (2048, 1536)) -> str:
    """A flat-colour PNG — cheap, for the geometry assertions."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, (120, 140, 160)).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


def _detailed_png(size: tuple[int, int] = (2048, 1536)) -> str:
    """
    A PNG that does not compress away, standing in for a shaded CAD render.

    A flat image is the wrong fixture for payload assertions: PNG stores one
    like that in a few KB, which a JPEG of any size cannot beat.
    """
    import os

    from PIL import Image

    noise = os.urandom(size[0] * size[1] * 3)
    buffer = io.BytesIO()
    Image.frombytes("RGB", size, noise).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


def _size(b64: str) -> tuple[int, int]:
    from PIL import Image

    return Image.open(io.BytesIO(base64.b64decode(b64))).size


# ---------------------------------------------------------------------------
# Downscaling
# ---------------------------------------------------------------------------

def test_shrink_fits_the_long_edge_and_re_encodes_as_jpeg():
    data, mime_type = vision.shrink(_png())

    assert mime_type == "image/jpeg"
    assert max(_size(data)) == vision.MAX_EDGE


def test_shrink_cuts_the_payload_of_a_detailed_render():
    original = _detailed_png()
    data, _ = vision.shrink(original)

    assert len(data) < len(original) / 2


def test_shrink_preserves_aspect_ratio():
    data, _ = vision.shrink(_png((2000, 1000)))
    width, height = _size(data)
    assert (width, height) == (vision.MAX_EDGE, vision.MAX_EDGE // 2)


def test_a_small_render_is_not_upscaled():
    data, _ = vision.shrink(_png((320, 240)))
    assert _size(data) == (320, 240)


def test_shrink_falls_back_to_the_original_png_on_bad_bytes():
    # A resize problem must never cost the user a turn.
    assert vision.shrink("not base64 at all") == ("not base64 at all", "image/png")


# ---------------------------------------------------------------------------
# Content-block format
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("style,expected", [
    ("v1", {"type": "image", "base64": "DATA", "mime_type": "image/png"}),
    ("source_type", {
        "type": "image", "source_type": "base64", "data": "DATA", "mime_type": "image/png",
    }),
    ("image_url", {"type": "image_url", "image_url": {"url": "data:image/png;base64,DATA"}}),
])
def test_image_block_honours_the_env_override(monkeypatch, style, expected):
    monkeypatch.setenv(vision.IMAGE_BLOCK_ENV, style)
    assert vision.image_block("DATA", "image/png") == expected


def test_a_bogus_override_is_ignored(monkeypatch):
    monkeypatch.setenv(vision.IMAGE_BLOCK_ENV, "sideways")
    monkeypatch.setattr(vision, "_core_version", lambda: (1, 2, 3))
    assert vision._block_style() == "v1"


@pytest.mark.parametrize("version,expected", [
    ((1, 0, 0), "v1"),
    ((0, 3, 59), "source_type"),
    ((0, 3, 49), "source_type"),
    ((0, 3, 10), "image_url"),
    ((), "image_url"),          # version unreadable: use the oldest shape
])
def test_block_style_follows_the_installed_core_version(monkeypatch, version, expected):
    monkeypatch.delenv(vision.IMAGE_BLOCK_ENV, raising=False)
    monkeypatch.setattr(vision, "_core_version", lambda: version)
    assert vision._block_style() == expected


def test_core_version_reads_as_a_tuple_of_ints():
    # Whatever is installed, this must not raise and must not return junk.
    assert all(isinstance(part, int) for part in vision._core_version())


# ---------------------------------------------------------------------------
# The message itself
# ---------------------------------------------------------------------------

def test_review_message_is_text_then_image():
    message = vision.render_review_message(_png((64, 64)))

    assert isinstance(message, HumanMessage)
    text, image = message.content
    assert text["type"] == "text"
    assert "inspect" in text["text"].lower()
    assert image["type"] in ("image", "image_url")
