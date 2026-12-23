"""Image tools: look at workspace images (view_image) and generate or edit them (generate_image).

view_image returns exact facts as text; the picture itself is sent to the model as a user message right
after the tool results (see `with_images`), because tool results are text-only for most providers.
Rendered pictures are cached in memory by tool call id, so checkpoints only store the image paths.
"""

import base64
import io
import logging
from collections import OrderedDict
from collections.abc import Sequence
from typing import Annotated, Any

import httpx
from langchain_core.messages import AnyMessage, HumanMessage, ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from .config import settings
from .workspace import _secret_error, is_secret, safe_path

log = logging.getLogger(__name__)

OUTPUT_SUFFIXES = {".png": "PNG", ".webp": "WEBP"}
MAX_VIEW_PATHS = 8
VIEW_EDGE = 768  # longest edge of a single viewed image
TILE_EDGE = 256  # tile size on a contact sheet
LABEL_HEIGHT = 18
MAX_SHEET_COLUMNS = 4
MAX_SOURCE_BYTES = 25_000_000
MAX_INLINE_PNG_BYTES = 1_500_000  # larger renders are sent as JPEG
REF_MIN_EDGE = 512  # small sprites are enlarged so image models can see them
REF_MAX_EDGE = 2048
KEEP_PICTURES = 3  # latest view_image results whose pictures the model still gets
RENDER_CACHE_SIZE = 32


class ImageToolError(Exception):
    pass


def _open(rel: str) -> Image.Image:
    target = safe_path(rel)
    if target.suffix.lower() == ".svg":
        raise ImageToolError(
            f"{rel} is an SVG. Render it to PNG first (e.g. with cairosvg via run_in_podman), "
            "then view the PNG."
        )
    if not target.is_file():
        raise ImageToolError(f"{rel} does not exist or is not a file.")
    if is_secret(target):
        raise ImageToolError(_secret_error(rel).removeprefix("Error: "))
    if target.stat().st_size > MAX_SOURCE_BYTES:
        raise ImageToolError(f"{rel} is larger than {MAX_SOURCE_BYTES // 1_000_000} MB.")
    try:
        img = Image.open(target)
        img.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ImageToolError(f"{rel} is not a readable image: {exc}") from None
    return img


def describe(rel: str, img: Image.Image) -> str:
    """Exact facts a vision model is bad at judging: size, transparency, colors, content box."""
    width, height = img.size
    rgba = img.convert("RGBA")
    alpha = rgba.getchannel("A")
    if alpha.getextrema()[0] == 255:
        transparency = "opaque"
    else:
        clear = sum(alpha.histogram()[:8]) * 100 / (width * height)
        right, bottom = width - 1, height - 1
        corners = [alpha.getpixel(p) for p in ((0, 0), (right, 0), (0, bottom), (right, bottom))]
        kind = "transparent background" if all(a < 8 for a in corners) else "partly transparent"
        transparency = f"{kind} ({clear:.0f}% clear pixels)"
    colors = rgba.getcolors(maxcolors=256)
    frames = getattr(img, "n_frames", 1)
    parts = [
        f"{width}x{height}",
        img.format or img.mode,
        transparency,
        f"{len(colors)} colors" if colors else "more than 256 colors",
        f"content box {alpha.getbbox()}" if transparency != "opaque" else "",
        f"{frames} frames" if frames > 1 else "",
    ]
    return f"{rel}: " + ", ".join(p for p in parts if p)


def _fit(img: Image.Image, edge: int) -> Image.Image:
    """Enlarge small images by a whole factor (crisp pixels) or shrink large ones to fit `edge`."""
    rgba = img.convert("RGBA")
    longest = max(rgba.size)
    if longest * 2 <= edge:
        factor = edge // longest
        return rgba.resize((rgba.width * factor, rgba.height * factor), Image.Resampling.NEAREST)
    if longest > edge:
        return ImageOps.contain(rgba, (edge, edge), Image.Resampling.LANCZOS)
    return rgba


def _checkerboard(size: tuple[int, int], cell: int = 16) -> Image.Image:
    board = Image.new("RGBA", size, (200, 200, 200, 255))
    draw = ImageDraw.Draw(board)
    for y in range(0, size[1], cell):
        for x in range((y // cell) % 2 * cell, size[0], cell * 2):
            draw.rectangle([x, y, x + cell - 1, y + cell - 1], fill=(235, 235, 235, 255))
    return board


def render(images: Sequence[tuple[str, Image.Image]]) -> tuple[str, str]:
    """One picture for the model: the image, or a labeled contact sheet. Returns (mime type, base64)."""
    if len(images) == 1:
        tile = _fit(images[0][1], VIEW_EDGE)
        sheet = _checkerboard(tile.size)
        sheet.alpha_composite(tile)
    else:
        columns = min(len(images), MAX_SHEET_COLUMNS)
        rows = -(-len(images) // columns)
        cell_h = TILE_EDGE + LABEL_HEIGHT
        sheet = Image.new("RGBA", (columns * TILE_EDGE, rows * cell_h), (255, 255, 255, 255))
        draw = ImageDraw.Draw(sheet)
        for i, (rel, img) in enumerate(images):
            x, y = (i % columns) * TILE_EDGE, (i // columns) * cell_h
            tile = _fit(img, TILE_EDGE - 8)
            sheet.alpha_composite(_checkerboard((TILE_EDGE - 8, TILE_EDGE - 8)), (x + 4, y + 4))
            sheet.alpha_composite(tile, (x + 4 + (TILE_EDGE - 8 - tile.width) // 2,
                                         y + 4 + (TILE_EDGE - 8 - tile.height) // 2))
            draw.text((x + 4, y + TILE_EDGE + 2), f"{i + 1}. {rel}"[:40], fill=(0, 0, 0, 255))
    rgb = sheet.convert("RGB")
    buffer = io.BytesIO()
    rgb.save(buffer, "PNG", optimize=True)
    mime = "image/png"
    if buffer.tell() > MAX_INLINE_PNG_BYTES:
        buffer = io.BytesIO()
        rgb.save(buffer, "JPEG", quality=85)
        mime = "image/jpeg"
    return mime, base64.b64encode(buffer.getvalue()).decode()


_rendered: OrderedDict[str, tuple[str, str]] = OrderedDict()


def _remember(call_id: str, picture: tuple[str, str]) -> None:
    _rendered[call_id] = picture
    _rendered.move_to_end(call_id)
    while len(_rendered) > RENDER_CACHE_SIZE:
        _rendered.popitem(last=False)


@tool(response_format="content_and_artifact")
def view_image(
    paths: list[str], tool_call_id: Annotated[str, InjectedToolCallId]
) -> tuple[str, dict[str, Any]]:
    """Look at workspace images (PNG, JPEG, WebP, GIF). You get the picture plus exact facts.

    Pass several paths (max 8) to compare them side by side on one labeled sheet, e.g. a sprite set or
    an image before and after an edit. Transparent areas show as a gray checkerboard; small sprites are
    enlarged with crisp pixels. Trust the facts (size, transparency, colors, content box) for exact
    checks and use the picture for style, shapes, readability and consistency.
    """
    if not paths:
        return "Error: pass at least one image path.", {}
    if len(paths) > MAX_VIEW_PATHS:
        return f"Error: at most {MAX_VIEW_PATHS} images per call.", {}
    facts, images = [], []
    for rel in paths:
        try:
            img = _open(rel)
        except (ImageToolError, ValueError) as exc:
            facts.append(f"Error: {exc}")
            continue
        facts.append(describe(rel, img))
        images.append((rel, img))
    if not images:
        return "\n".join(facts), {}
    _remember(tool_call_id, render(images))
    shown = [rel for rel, _ in images]
    return "\n".join(facts) + "\n(The picture follows in the next message.)", {"paths": shown}


def _picture_for(message: ToolMessage) -> tuple[str, str] | None:
    picture = _rendered.get(message.tool_call_id)
    if picture is None:
        # Not cached (e.g. resumed after a restart): render the files as they are now.
        try:
            picture = render([(rel, _open(rel)) for rel in message.artifact["paths"]])
        except (ImageToolError, ValueError) as exc:
            log.debug("Could not re-render %s: %s", message.artifact, exc)
            return None
        _remember(message.tool_call_id, picture)
    return picture


def _picture_message(results: list[ToolMessage]) -> HumanMessage:
    content: list[dict] = []
    for message in results:
        paths = ", ".join(message.artifact["paths"])
        picture = _picture_for(message)
        if picture is None:
            content.append({"type": "text", "text": f"[view_image: {paths} could not be shown again]"})
            continue
        mime, data = picture
        content.append({"type": "text", "text": f"[view_image: {paths}]"})
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
    return HumanMessage(content=content)


def with_images(messages: Sequence[AnyMessage]) -> list[AnyMessage]:
    """Model input with the pictures of view_image results.

    Each block of tool results is followed by one user message with its pictures. Only the latest
    KEEP_PICTURES views keep their picture; older ones keep only their text facts, to limit cost.
    """
    views = [
        i for i, m in enumerate(messages)
        if isinstance(m, ToolMessage) and m.name == "view_image" and m.status != "error"
        and isinstance(m.artifact, dict) and m.artifact.get("paths")
    ]
    if not views:
        return list(messages)
    keep = set(views[-KEEP_PICTURES:])
    result: list[AnyMessage] = []
    pending: list[ToolMessage] = []
    for i, message in enumerate(messages):
        if pending and not isinstance(message, ToolMessage):
            result.append(_picture_message(pending))
            pending = []
        result.append(message)
        if i in keep:
            pending.append(message)
    if pending:
        result.append(_picture_message(pending))
    return result


# ---------------------------------------------------------------------------
# Image generation and editing through OpenRouter's Images API
# ---------------------------------------------------------------------------
_capabilities: dict[str, dict] = {}


async def model_capabilities(model: str) -> dict | None:
    """`supported_parameters` of an image model, or None if they could not be fetched."""
    if model in _capabilities:
        return _capabilities[model]
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(f"{settings.openrouter_base_url}/images/models")
            response.raise_for_status()
            models = response.json().get("data") or []
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not fetch image model capabilities: %s", exc)
        return None
    for entry in models:
        _capabilities[entry.get("id")] = entry.get("supported_parameters") or {}
    if model not in _capabilities:
        raise ImageToolError(
            f"IMAGE_MODEL {model!r} is not an OpenRouter image model. "
            "See https://openrouter.ai/models?output_modalities=image"
        )
    return _capabilities[model]


def _values(caps: dict | None, name: str) -> list | None:
    """Accepted values of an enum parameter; None when unknown, [] when unsupported."""
    if caps is None:
        return None
    descriptor = caps.get(name)
    if descriptor is None:
        return []
    return list(descriptor.get("values") or []) or None


def _reference(rel: str) -> dict:
    img = _open(rel)
    rgba = img.convert("RGBA")
    longest = max(rgba.size)
    if longest < REF_MIN_EDGE:
        factor = -(-REF_MIN_EDGE // longest)
        rgba = rgba.resize((rgba.width * factor, rgba.height * factor), Image.Resampling.NEAREST)
    elif longest > REF_MAX_EDGE:
        rgba = ImageOps.contain(rgba, (REF_MAX_EDGE, REF_MAX_EDGE), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    rgba.save(buffer, "PNG")
    data = base64.b64encode(buffer.getvalue()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}


def build_request(
    prompt: str, references: list[dict], aspect_ratio: str, transparent: bool, caps: dict | None
) -> tuple[dict, list[str]]:
    """Request body for the configured image model, plus notes about settings it can't honor."""
    notes: list[str] = []
    body: dict[str, Any] = {"model": settings.image_model, "prompt": prompt, "n": 1}
    if references:
        refs = (caps or {}).get("input_references")
        if caps is not None and refs is None:
            raise ImageToolError(f"{settings.image_model} cannot edit images; call without references.")
        if refs and len(references) > refs.get("max", len(references)):
            raise ImageToolError(f"{settings.image_model} accepts at most {refs['max']} reference images.")
        body["input_references"] = references
    elif ((caps or {}).get("input_references") or {}).get("min", 0) > 0:
        raise ImageToolError(f"{settings.image_model} only edits images; pass at least one reference.")

    ratios = _values(caps, "aspect_ratio")
    if ratios is None or aspect_ratio in ratios:
        body["aspect_ratio"] = aspect_ratio
    else:
        notes.append(f"aspect ratio {aspect_ratio} unsupported, used the model default")
    resolutions = _values(caps, "resolution")
    if resolutions and "1K" in resolutions:
        body["resolution"] = "1K"  # sprites are downscaled anyway; keeps cost and size low
    formats = _values(caps, "output_format")
    if formats is None or "png" in formats:
        body["output_format"] = "png"
    if transparent:
        backgrounds = _values(caps, "background")
        if backgrounds is None or "transparent" in backgrounds:
            body["background"] = "transparent"
        else:
            notes.append(
                "this model can't make transparent backgrounds: ask for a flat single-color background "
                "and remove it with Pillow via run_in_podman"
            )
    return body, notes


async def _post_image(body: dict) -> tuple[bytes, float | None]:
    headers = {
        "Authorization": f"Bearer {settings.openrouter_api_key}",
        "HTTP-Referer": "http://localhost:3000",
        "X-Title": "CrewForge",
    }
    async with httpx.AsyncClient(timeout=settings.image_timeout_sec) as client:
        response = await client.post(f"{settings.openrouter_base_url}/images", json=body, headers=headers)
        if response.status_code >= 400:
            try:
                error = response.json().get("error") or {}
                message = error.get("message") if isinstance(error, dict) else str(error)
            except ValueError:
                message = response.text[:300]
            raise ImageToolError(f"HTTP {response.status_code}: {message or 'no details'}")
        payload = response.json()
        items = payload.get("data") or []
        if not items:
            raise ImageToolError("the model returned no image")
        item = items[0]
        if item.get("b64_json"):
            data = base64.b64decode(item["b64_json"])
        elif item.get("url"):
            download = await client.get(item["url"])
            download.raise_for_status()
            data = download.content
        else:
            raise ImageToolError("the response had neither image data nor a URL")
    return data, (payload.get("usage") or {}).get("cost")


@tool
async def generate_image(
    prompt: str,
    path: str,
    references: list[str] | None = None,
    aspect_ratio: str = "1:1",
    transparent_background: bool = True,
) -> str:
    """Generate a new image, or edit workspace images, with the image model; saves a PNG or WebP file.

    - Without references: creates a new image from the prompt.
    - With references (workspace image paths): the first one is the image to edit, e.g. "recolor the
      armor blue, keep everything else the same"; further ones are style or content references, e.g. the
      style sheet or other sprites of the set. To fix an image, pass it as the first reference with the
      requested changes as the prompt.
    Describe the whole result: subject, style, view angle, framing, e.g. "single sprite, centered, full
    body, no text, no shadow". Output is about 1K pixels: downscale, crop or slice it to the exact sprite
    size with Pillow via run_in_podman. Always check the result with view_image.
    Each call costs money; the user may deny it.
    """
    if not settings.openrouter_api_key:
        return "Error: OPENROUTER_API_KEY is not set; image generation is unavailable."
    try:
        target = safe_path(path)
        if target.suffix.lower() not in OUTPUT_SUFFIXES:
            return f"Error: path must end with {' or '.join(OUTPUT_SUFFIXES)}."
        refs = [_reference(rel) for rel in references or []]
        caps = await model_capabilities(settings.image_model)
        body, notes = build_request(prompt, refs, aspect_ratio, transparent_background, caps)
        data, cost = await _post_image(body)
        img = Image.open(io.BytesIO(data))
        img.load()
    except (ImageToolError, ValueError, UnidentifiedImageError, OSError) as exc:
        return f"Error: image generation failed: {exc}"
    except httpx.HTTPError as exc:
        return f"Error: image generation failed: {type(exc).__name__}: {exc}"

    target.parent.mkdir(parents=True, exist_ok=True)
    img.save(target, OUTPUT_SUFFIXES[target.suffix.lower()])
    summary = describe(path, Image.open(target))
    used = f"{settings.image_model}" + (f", ${cost:.3f}" if isinstance(cost, int | float) else "")
    note = f" Note: {'; '.join(notes)}." if notes else ""
    return f"Wrote {summary} ({used}).{note} Check it with view_image."
