"""
Feeding FreeCAD renders back to the model.

`get_screenshot` returns the base64 PNG as its ToolMessage artifact, which
LangChain does not serialise to the provider. The reason node reads that
artifact off the newest tool batch and turns it into an *ephemeral* HumanMessage,
appended to the outgoing request and never written back to state. This happens
on every render, for any model that can accept images. (The same artifact is separately copied into
`state["last_screenshot"]` for the Streamlit UI — that path is unchanged.)

Ephemeral is not an optimisation — persisting it breaks three things:

  * agent/history.py treats every HumanMessage as a user-turn boundary, so a
    persisted injection would let `trim_history` discard the real user request,
    and would reset `steps_since_last_human` on every screenshot — disarming
    the MAX_ITERATIONS guard in agent/graph.py.
  * `_size()` in agent/history.py measures `len(str(content))`, so one image
    would consume ~1.4x its base64 length of the 120k-char history budget and
    evict real history.
  * The SQLite checkpointer writes full state every step, so every PNG would be
    stored once per step, forever.

It also means only the newest render is ever in context, so the model cannot
mistake a stale frame for the current state of the document.
"""

import base64
import io
import logging
import os

from langchain_core.messages import HumanMessage

logger = logging.getLogger(__name__)

MAX_EDGE = 1024       # longest side in px; ~1.0-1.1k image tokens
JPEG_QUALITY = 80

# langchain-core has shipped three multimodal content-block shapes. The style is
# picked from the installed version; set this to "v1", "source_type" or
# "image_url" to override (useful when a provider lags its core release).
IMAGE_BLOCK_ENV = "FREECAD_AGENT_IMAGE_BLOCK"
_BLOCK_STYLES = ("v1", "source_type", "image_url")

REVIEW_PREAMBLE = (
    "This is the FreeCAD viewport as it looks right now, after your last change. "
    "Inspect it before you answer: check the overall shape, the number of visible "
    "features, and the proportions against what the user asked for. If it matches, "
    "say so briefly. If it does not, fix the model and re-render."
)


def _core_version() -> tuple[int, ...]:
    """Installed langchain-core version as a tuple, or () if it can't be read."""
    try:
        from importlib.metadata import version
        raw = version("langchain-core")
    except Exception:
        return ()
    parts: list[int] = []
    for piece in raw.split("."):
        digits = "".join(c for c in piece if c.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _block_style() -> str:
    override = os.environ.get(IMAGE_BLOCK_ENV, "").strip().lower()
    if override in _BLOCK_STYLES:
        return override
    version = _core_version()
    if version >= (1,):
        return "v1"
    if version >= (0, 3, 49):
        return "source_type"
    return "image_url"


def image_block(data: str, mime_type: str) -> dict:
    """A single provider-agnostic image content block. The only format swap point."""
    style = _block_style()
    if style == "v1":
        return {"type": "image", "base64": data, "mime_type": mime_type}
    if style == "source_type":
        return {"type": "image", "source_type": "base64", "data": data, "mime_type": mime_type}
    return {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{data}"}}


def shrink(png_b64: str, max_edge: int = MAX_EDGE) -> tuple[str, str]:
    """
    (base64_data, mime_type) for the render, scaled to fit max_edge.

    Falls back to the untouched PNG if Pillow is missing or the bytes won't
    decode — a resize problem must never cost the user a turn.
    """
    try:
        from PIL import Image

        image = Image.open(io.BytesIO(base64.b64decode(png_b64)))
        image.thumbnail((max_edge, max_edge), Image.LANCZOS)
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=JPEG_QUALITY)
        return base64.b64encode(buffer.getvalue()).decode(), "image/jpeg"
    except Exception:
        logger.debug("render downscale failed; sending the original PNG", exc_info=True)
        return png_b64, "image/png"


def render_review_message(png_b64: str) -> HumanMessage:
    """The ephemeral message that shows the model its own work."""
    data, mime_type = shrink(png_b64)
    return HumanMessage(
        content=[{"type": "text", "text": REVIEW_PREAMBLE}, image_block(data, mime_type)]
    )
