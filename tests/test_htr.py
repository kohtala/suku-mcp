from __future__ import annotations

import contextlib
import io
import math
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PIL import Image as PILImage

from suku_mcp import htr


def _make_test_jpeg(width: int = 1000, height: int = 1000) -> bytes:
    """Create a minimal in-memory JPEG of the given size."""
    img = PILImage.new("RGB", (width, height), color=(240, 235, 220))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _FakeTensor:
    def __init__(self) -> None:
        self.to_calls: list[tuple[str | None, Any]] = []

    def to(self, *, device: str | None = None, dtype: Any = None) -> _FakeTensor:
        self.to_calls.append((device, dtype))
        return self


class _FakeModel:
    def __init__(self) -> None:
        self.to_calls: list[tuple[str | None, Any]] = []
        self.eval_called = False
        self.generate_calls: list[Any] = []

    def to(self, *, device: str | None = None, dtype: Any = None) -> _FakeModel:
        self.to_calls.append((device, dtype))
        return self

    def eval(self) -> _FakeModel:
        self.eval_called = True
        return self

    def generate(self, pixel_values: Any) -> list[list[int]]:
        self.generate_calls.append(pixel_values)
        return [[1, 2, 3]]


class _FakeProcessor:
    def __init__(self, decoded_text: str = "Anders Mårtensson") -> None:
        self.decoded_text = decoded_text
        self.seen_images: list[PILImage.Image] = []
        self.last_tensor: _FakeTensor | None = None

    def __call__(self, *, images: PILImage.Image, return_tensors: str) -> SimpleNamespace:
        assert return_tensors == "pt"
        self.seen_images.append(images)
        self.last_tensor = _FakeTensor()
        return SimpleNamespace(pixel_values=self.last_tensor)

    def batch_decode(self, ids: Any, *, skip_special_tokens: bool) -> list[str]:
        assert skip_special_tokens is True
        return [f"  {self.decoded_text}  "]


def _make_fake_ml_modules(
    *,
    cuda_available: bool = False,
    decoded_text: str = "Anders Mårtensson",
) -> tuple[SimpleNamespace, SimpleNamespace, _FakeProcessor, _FakeModel, MagicMock, MagicMock]:
    processor = _FakeProcessor(decoded_text=decoded_text)
    model = _FakeModel()

    proc_from_pretrained = MagicMock(return_value=processor)
    model_from_pretrained = MagicMock(return_value=model)

    fake_torch = SimpleNamespace(
        float16="torch.float16",
        float32="torch.float32",
        cuda=SimpleNamespace(is_available=lambda: cuda_available),
        no_grad=contextlib.nullcontext,
    )
    fake_transformers = SimpleNamespace(
        TrOCRProcessor=SimpleNamespace(from_pretrained=proc_from_pretrained),
        VisionEncoderDecoderModel=SimpleNamespace(from_pretrained=model_from_pretrained),
    )
    return (
        fake_torch,
        fake_transformers,
        processor,
        model,
        proc_from_pretrained,
        model_from_pretrained,
    )


def _patch_imports(
    monkeypatch: pytest.MonkeyPatch,
    fake_torch: Any,
    fake_transformers: Any,
) -> None:
    def _fake_import(name: str) -> Any:
        if name == "torch":
            if isinstance(fake_torch, Exception):
                raise fake_torch
            return fake_torch
        if name == "transformers":
            if isinstance(fake_transformers, Exception):
                raise fake_transformers
            return fake_transformers
        raise AssertionError(f"Unexpected dynamic import: {name}")

    monkeypatch.setattr(htr.importlib, "import_module", _fake_import)


def test_crop_coordinates_and_transcription_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_torch, fake_transformers, processor, model, proc_loader, model_loader = (
        _make_fake_ml_modules(cuda_available=False, decoded_text="Henric Ericsson")
    )
    _patch_imports(monkeypatch, fake_torch, fake_transformers)
    monkeypatch.delenv(htr.HTR_MODEL_ENV_VAR, raising=False)

    raw_img = _make_test_jpeg(1000, 1000)
    fetched: list[tuple[str, bool]] = []

    def fake_fetch(url: str, refresh: bool) -> bytes:
        fetched.append((url, refresh))
        return raw_img

    recognizer = htr.HTRRecognizer()
    result = htr.transcribe_image_crop(
        "https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php?bid=1&pnum=2",
        0.1,
        0.2,
        0.6,
        0.3,
        fetch_image_bytes=fake_fetch,
        recognizer=recognizer,
    )

    assert result["ok"] is True
    assert result["text"] == "Henric Ericsson"
    assert result["model"] == htr.DEFAULT_HTR_MODEL
    assert result["device"] == "cpu"
    assert result["dtype"] == "float32"
    assert result["crop_px"] == {"width": 500, "height": 100, "box": [100, 200, 600, 300]}
    assert fetched == [
        ("https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php?bid=1&pnum=2", False)
    ]
    assert len(processor.seen_images) == 1
    assert processor.seen_images[0].size == (500, 100)
    assert model.to_calls == [("cpu", "torch.float32")]
    assert model.eval_called is True
    assert processor.last_tensor is not None
    assert processor.last_tensor.to_calls == [("cpu", "torch.float32")]
    proc_loader.assert_called_once_with(htr.DEFAULT_HTR_MODEL)
    model_loader.assert_called_once_with(htr.DEFAULT_HTR_MODEL)


@pytest.mark.parametrize(
    "coords",
    [
        (-0.1, 0.0, 0.5, 0.2),
        (0.0, 0.0, 1.1, 0.2),
        (0.5, 0.1, 0.5, 0.2),
        (0.6, 0.1, 0.4, 0.2),
        (0.1, 0.4, 0.5, 0.3),
        (math.nan, 0.1, 0.5, 0.2),
        (0.1, 0.1, math.inf, 0.2),
    ],
)
def test_invalid_crop_coordinates_rejected_before_fetch(
    coords: tuple[float, float, float, float],
) -> None:
    fetch_called = False

    def fake_fetch(_url: str, _refresh: bool) -> bytes:
        nonlocal fetch_called
        fetch_called = True
        return b""

    recognizer = htr.HTRRecognizer()
    result = htr.transcribe_image_crop(
        "https://example.invalid/page",
        *coords,
        fetch_image_bytes=fake_fetch,
        recognizer=recognizer,
    )

    assert result["ok"] is False
    assert "error" in result
    assert fetch_called is False
    assert recognizer.is_loaded is False


def test_overly_tall_crop_rejected_without_loading_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _should_not_import(name: str) -> Any:
        raise AssertionError(f"Model dependencies should not be imported: {name}")

    monkeypatch.setattr(htr.importlib, "import_module", _should_not_import)

    raw_img = _make_test_jpeg(1000, 1000)
    recognizer = htr.HTRRecognizer()

    # 400x300 px: height (300) > width * 0.6 (240) and height > 250 -> reject
    result = htr.transcribe_image_crop(
        "https://example.invalid/page",
        0.1,
        0.1,
        0.5,
        0.4,
        fetch_image_bytes=lambda _u, _r: raw_img,
        recognizer=recognizer,
    )

    assert result["ok"] is False
    assert "too tall" in result["error"].lower()
    assert "single line" in result["error"].lower()
    assert result["crop_px"] == {"width": 400, "height": 300, "box": [100, 100, 500, 400]}
    assert recognizer.is_loaded is False


def test_short_date_crop_and_wide_highres_line_allowed() -> None:
    # Small square-ish date crop (120x100): height <= 250 -> allowed
    assert htr.check_single_line_geometry(120, 100) is None
    # High-DPI wide single line (800x260): height <= width * 0.6 (480) -> allowed
    assert htr.check_single_line_geometry(800, 260) is None
    # Multi-line block (350x260): height > 210 and height > 250 -> rejected
    assert htr.check_single_line_geometry(350, 260) is not None


def test_missing_dependency_returns_clear_install_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_imports(
        monkeypatch,
        ModuleNotFoundError("No module named 'torch'"),
        ModuleNotFoundError("No module named 'transformers'"),
    )

    raw_img = _make_test_jpeg(1000, 1000)
    recognizer = htr.HTRRecognizer()

    result = htr.transcribe_image_crop(
        "https://example.invalid/page",
        0.1,
        0.2,
        0.6,
        0.3,
        fetch_image_bytes=lambda _u, _r: raw_img,
        recognizer=recognizer,
    )

    assert result["ok"] is False
    assert "suku-mcp[htr]" in result["error"]
    assert "--extra htr" in result["error"]
    assert recognizer.is_loaded is False


def test_lazy_loading_caches_model_and_supports_cuda_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_torch, fake_transformers, _processor, model, proc_loader, model_loader = (
        _make_fake_ml_modules(cuda_available=True, decoded_text="1731 Nov 16")
    )
    _patch_imports(monkeypatch, fake_torch, fake_transformers)
    monkeypatch.setenv(htr.HTR_MODEL_ENV_VAR, "custom/trocr-model")

    raw_img = _make_test_jpeg(1000, 1000)
    recognizer = htr.HTRRecognizer()

    # Not loaded on instantiation
    assert recognizer.is_loaded is False
    assert proc_loader.call_count == 0
    assert model_loader.call_count == 0

    first = htr.transcribe_image_crop(
        "https://example.invalid/page1",
        0.1,
        0.1,
        0.5,
        0.2,
        fetch_image_bytes=lambda _u, _r: raw_img,
        recognizer=recognizer,
    )
    assert first["ok"] is True
    assert first["model"] == "custom/trocr-model"
    assert first["device"] == "cuda"
    assert first["dtype"] == "float16"
    assert recognizer.is_loaded is True
    assert proc_loader.call_count == 1
    assert model_loader.call_count == 1
    assert model.to_calls == [("cuda", "torch.float16")]

    # Second call reuses the already-loaded model without reloading
    second = htr.transcribe_image_crop(
        "https://example.invalid/page2",
        0.1,
        0.2,
        0.5,
        0.3,
        fetch_image_bytes=lambda _u, _r: raw_img,
        recognizer=recognizer,
    )
    assert second["ok"] is True
    assert proc_loader.call_count == 1
    assert model_loader.call_count == 1


def test_server_imports_and_registers_transcribe_crop_without_torch() -> None:
    from suku_mcp import server

    tool_names = [t.name for t in server.mcp._tool_manager.list_tools()]
    assert "transcribe_crop" in tool_names


def test_enable_pos_encoding_interpolation_wraps_configured_encoder() -> None:
    seen_kwargs: list[dict[str, Any]] = []

    class _FakeProj:
        def __call__(self, x: Any) -> Any:
            return self

        def flatten(self, dim: int) -> Any:
            return self

        def transpose(self, d0: int, d1: int) -> str:
            return f"projected:{d0},{d1}"

    class _FakeEmbeddings:
        def __init__(self) -> None:
            self.patch_embeddings = SimpleNamespace(
                projection=_FakeProj(),
                forward=lambda *a, **kw: "orig-patch",
            )

        def forward(self, *args: Any, **kwargs: Any) -> str:
            seen_kwargs.append(dict(kwargs))
            return "ok"

    model = SimpleNamespace(
        config=SimpleNamespace(interpolate_pos_encoding=True),
        encoder=SimpleNamespace(embeddings=_FakeEmbeddings()),
    )
    htr._enable_pos_encoding_interpolation(model)

    assert model.encoder.embeddings.forward("pv") == "ok"
    assert seen_kwargs == [{"interpolate_pos_encoding": True}]
    assert model.encoder.embeddings.patch_embeddings.forward("pv") == "projected:1,2"

