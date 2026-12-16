from __future__ import annotations

import importlib
import io
import math
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict

from mcp.server.mcpserver import MCPServer
from PIL import Image as PILImage

DEFAULT_HTR_MODEL = "Kansallisarkisto/multicentury-htr-model"
HTR_MODEL_ENV_VAR = "SUKU_HTR_MODEL"

# Guard thresholds for single-line TrOCR crops: reject regions that are clearly
# multi-line (both relatively tall and taller than a typical single handwritten line).
MAX_SINGLE_LINE_ASPECT_RATIO = 0.6
MAX_SINGLE_LINE_HEIGHT_PX = 250

INSTALL_INSTRUCTIONS = (
    "Optional HTR dependencies (`torch` and `transformers`) are not installed. "
    "Install them with:\n"
    '  uv --directory suku-mcp sync --extra htr\n'
    'or:\n'
    '  pip install "suku-mcp[htr]"'
)

ImageBytesFetcher = Callable[[str, bool], bytes]


class CropDimensions(TypedDict):
    width: int
    height: int
    box: list[int]


class TranscriptionResult(TypedDict):
    ok: bool
    text: NotRequired[str]
    error: NotRequired[str]
    model: NotRequired[str]
    device: NotRequired[str]
    dtype: NotRequired[str]
    crop_px: NotRequired[CropDimensions]


class HTRDependencyError(RuntimeError):
    """Raised when optional PyTorch / Transformers dependencies are missing."""


@dataclass(frozen=True)
class _LoadedModel:
    model_id: str
    processor: Any
    model: Any
    device: str
    dtype_name: str
    dtype: Any
    torch_mod: Any


def get_htr_model_id() -> str:
    """Return the configured Hugging Face model ID for TrOCR inference."""
    configured = os.environ.get(HTR_MODEL_ENV_VAR, "").strip()
    return configured or DEFAULT_HTR_MODEL


def validate_crop_coords(
    crop_left: float,
    crop_top: float,
    crop_right: float,
    crop_bottom: float,
) -> str | None:
    """Validate normalized crop coordinates in [0.0, 1.0]."""
    coords = (crop_left, crop_top, crop_right, crop_bottom)
    if any(not math.isfinite(c) for c in coords):
        return "Crop coordinates must be finite numbers in [0.0, 1.0]."
    if not (0.0 <= crop_left < crop_right <= 1.0 and 0.0 <= crop_top < crop_bottom <= 1.0):
        return (
            "Crop coordinates must satisfy 0.0 <= crop_left < crop_right <= 1.0 "
            "and 0.0 <= crop_top < crop_bottom <= 1.0."
        )
    return None


def crop_image_bytes(
    raw: bytes,
    crop_left: float,
    crop_top: float,
    crop_right: float,
    crop_bottom: float,
) -> tuple[PILImage.Image, CropDimensions]:
    """Decode raw image bytes and return the RGB cropped PIL image and pixel dimensions."""
    with PILImage.open(io.BytesIO(raw)) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        x0 = max(0, min(w - 1, int(round(crop_left * w))))
        y0 = max(0, min(h - 1, int(round(crop_top * h))))
        x1 = max(x0 + 1, min(w, int(round(crop_right * w))))
        y1 = max(y0 + 1, min(h, int(round(crop_bottom * h))))
        cropped = rgb.crop((x0, y0, x1, y1))
    dims: CropDimensions = {
        "width": cropped.width,
        "height": cropped.height,
        "box": [x0, y0, x1, y1],
    }
    return cropped, dims


def check_single_line_geometry(width: int, height: int) -> str | None:
    """Reject crops that are clearly too tall to contain a single line of text."""
    if height > width * MAX_SINGLE_LINE_ASPECT_RATIO and height > MAX_SINGLE_LINE_HEIGHT_PX:
        return (
            f"Crop is too tall for single-line HTR ({width}x{height} px; "
            f"height exceeds {MAX_SINGLE_LINE_ASPECT_RATIO:.1f} * width and "
            f"{MAX_SINGLE_LINE_HEIGHT_PX} px). TrOCR only reads one line at a time and "
            "produces garbled output on multi-line blocks. Please narrow crop_top and "
            "crop_bottom around a single line of text (e.g., one table cell, name, or date)."
        )
    return None


def _enable_pos_encoding_interpolation(model: Any) -> None:
    """Enable rectangular-input ViT position-embedding interpolation when configured.

    Models such as `Kansallisarkisto/multicentury-htr-model` set
    `config.interpolate_pos_encoding = True` with rectangular inputs (192x1024)
    on a ViT encoder whose nominal `image_size` is 384x384. Hugging Face's
    `VisionEncoderDecoderModel.generate()` does not forward that flag to
    `ViTEmbeddings.forward()`, so we bind it on the loaded encoder instance.
    """
    config = getattr(model, "config", None)
    if not getattr(config, "interpolate_pos_encoding", False):
        return
    encoder = getattr(model, "encoder", None)
    embeddings = getattr(encoder, "embeddings", None)
    if embeddings is None:
        return

    orig_embeddings_forward = embeddings.forward

    def _interpolated_embeddings_forward(*args: Any, **kwargs: Any) -> Any:
        kwargs["interpolate_pos_encoding"] = True
        return orig_embeddings_forward(*args, **kwargs)

    embeddings.forward = _interpolated_embeddings_forward

    patch_embeddings = getattr(embeddings, "patch_embeddings", None)
    if patch_embeddings is not None and hasattr(patch_embeddings, "projection"):
        def _interpolated_patch_forward(*args: Any, **kwargs: Any) -> Any:
            pixel_values = args[0] if args else kwargs["pixel_values"]
            return patch_embeddings.projection(pixel_values).flatten(2).transpose(1, 2)

        patch_embeddings.forward = _interpolated_patch_forward


class HTRRecognizer:
    """Lazily loaded TrOCR recognizer for single-line historical handwriting."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded: _LoadedModel | None = None

    @property
    def is_loaded(self) -> bool:
        """Return True if a TrOCR model is currently loaded in memory."""
        return self._loaded is not None

    def reset(self) -> None:
        """Unload any cached model reference (primarily for tests)."""
        with self._lock:
            self._loaded = None

    def _ensure_loaded(self) -> _LoadedModel:
        model_id = get_htr_model_id()
        loaded = self._loaded
        if loaded is not None and loaded.model_id == model_id:
            return loaded

        with self._lock:
            loaded = self._loaded
            if loaded is not None and loaded.model_id == model_id:
                return loaded

            try:
                torch_mod: Any = importlib.import_module("torch")
                transformers_mod: Any = importlib.import_module("transformers")
            except ImportError as exc:
                raise HTRDependencyError(f"{INSTALL_INSTRUCTIONS}\nDetails: {exc}") from exc

            use_cuda = bool(torch_mod.cuda.is_available())
            device = "cuda" if use_cuda else "cpu"
            dtype = torch_mod.float16 if use_cuda else torch_mod.float32
            dtype_name = "float16" if use_cuda else "float32"

            processor = transformers_mod.TrOCRProcessor.from_pretrained(model_id)
            model = transformers_mod.VisionEncoderDecoderModel.from_pretrained(model_id)
            _enable_pos_encoding_interpolation(model)
            model = model.to(device=device, dtype=dtype)
            model.eval()

            loaded = _LoadedModel(
                model_id=model_id,
                processor=processor,
                model=model,
                device=device,
                dtype_name=dtype_name,
                dtype=dtype,
                torch_mod=torch_mod,
            )
            self._loaded = loaded
            return loaded

    def transcribe_image(self, image: PILImage.Image) -> tuple[str, _LoadedModel]:
        """Run TrOCR inference on a single-line RGB PIL image."""
        loaded = self._ensure_loaded()
        inputs = loaded.processor(images=image, return_tensors="pt")
        pixel_values = inputs.pixel_values.to(device=loaded.device, dtype=loaded.dtype)
        with loaded.torch_mod.no_grad():
            generated_ids = loaded.model.generate(pixel_values)
        decoded: list[str] = loaded.processor.batch_decode(
            generated_ids,
            skip_special_tokens=True,
        )
        text = decoded[0].strip() if decoded else ""
        return text, loaded


def transcribe_image_crop(
    image_url: str,
    crop_left: float,
    crop_top: float,
    crop_right: float,
    crop_bottom: float,
    *,
    fetch_image_bytes: ImageBytesFetcher,
    recognizer: HTRRecognizer,
    refresh: bool = False,
) -> TranscriptionResult:
    """Fetch, crop, validate geometry, and transcribe a single handwritten line."""
    coord_err = validate_crop_coords(crop_left, crop_top, crop_right, crop_bottom)
    if coord_err is not None:
        return {"ok": False, "error": coord_err}

    raw = fetch_image_bytes(image_url, refresh)
    cropped, dims = crop_image_bytes(raw, crop_left, crop_top, crop_right, crop_bottom)

    geom_err = check_single_line_geometry(dims["width"], dims["height"])
    if geom_err is not None:
        return {"ok": False, "error": geom_err, "crop_px": dims}

    try:
        text, loaded = recognizer.transcribe_image(cropped)
    except HTRDependencyError as exc:
        return {"ok": False, "error": str(exc), "crop_px": dims}

    return {
        "ok": True,
        "text": text,
        "model": loaded.model_id,
        "device": loaded.device,
        "dtype": loaded.dtype_name,
        "crop_px": dims,
    }


def register_tools(
    mcp: MCPServer,
    *,
    fetch_image_bytes: ImageBytesFetcher,
    recognizer: HTRRecognizer | None = None,
) -> HTRRecognizer:
    """Register the optional HTR `transcribe_crop` tool on the given MCPServer."""
    active_recognizer = recognizer if recognizer is not None else HTRRecognizer()

    @mcp.tool()
    def transcribe_crop(
        image_url: str,
        crop_left: float,
        crop_top: float,
        crop_right: float,
        crop_bottom: float,
        refresh: bool = False,
    ) -> TranscriptionResult:
        """
        Transcribe a SINGLE LINE of historical handwriting from an SSHY or Astia/Digihakemisto
        scan using the National Archives of Finland TrOCR model
        (`Kansallisarkisto/multicentury-htr-model`, overridable via `SUKU_HTR_MODEL`).

        IMPORTANT FOR CALLERS:
        - The crop (`crop_left`, `crop_top`, `crop_right`, `crop_bottom` in normalized 0.0-1.0
          image coordinates) MUST contain **exactly one single line of text** (for example,
          one table cell, a single personal name, a place name, or a single date).
        - Multi-line crops (such as a whole household block or paragraph) produce garbled TrOCR
          output and will be rejected if the crop is too tall (`height > width * 0.6` and
          `height > 250` px).
        - First inspect the page with `fetch_image` / `astia_fetch_image` to find tight
          single-line coordinates, then pass the same viewer/image URL here to cross-check
          difficult 17th-19th century Kurrent/Swedish handwriting.
        - Reuses the server's local image cache unless `refresh=True`.
        """
        return transcribe_image_crop(
            image_url,
            crop_left,
            crop_top,
            crop_right,
            crop_bottom,
            fetch_image_bytes=fetch_image_bytes,
            recognizer=active_recognizer,
            refresh=refresh,
        )

    return active_recognizer
