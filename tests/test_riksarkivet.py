from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image as PILImage

from suku_mcp import analysis_store, cache_db, riksarkivet, server


def _make_test_jpeg(width: int = 800, height: int = 600) -> bytes:
    img = PILImage.new("RGB", (width, height), color=(235, 230, 215))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://sok.riksarkivet.se/bildvisning/A0040396_00175", "A0040396_00175"),
        ("https://sok.riksarkivet.se/bildvisning/A0040396_00175#?cv=174&xywh=0,0,100,100", "A0040396_00175"),
        ("https://lbiiif.riksarkivet.se/arkis!A0040396_00175/full/max/0/default.jpg", "A0040396_00175"),
        ("https://lbiiif.riksarkivet.se/arkis!A0040396_00175/full/full/0/default.jpg", "A0040396_00175"),
        ("https://lbiiif.riksarkivet.se/arkis%21A0040396_00175/info.json", "A0040396_00175"),
        ("riksarkivet:A0040396_00175", "A0040396_00175"),
        ("arkis!A0040396_00175", "A0040396_00175"),
        ("A0040396_00175", "A0040396_00175"),
        ("https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php?bid=123&pnum=4", None),
        ("https://astia.narc.fi/uusiastia/viewer/?fileId=1&aineistoId=2", None),
    ],
)
def test_parse_bild_id(raw: str, expected: str | None) -> None:
    assert riksarkivet.parse_bild_id(raw) == expected


def test_analysis_store_normalization_and_path(tmp_path: Path) -> None:
    canonical, kind = analysis_store.normalize_source_id(
        "https://lbiiif.riksarkivet.se/arkis!A0040396_00175/full/max/0/default.jpg"
    )
    assert canonical == "https://sok.riksarkivet.se/bildvisning/A0040396_00175"
    assert kind == "riksarkivet"

    path = analysis_store.record_path_for(canonical, analyses_dir=tmp_path)
    assert path == tmp_path / "riksarkivet" / "A0040396" / "A0040396_00175.json"

    single_path = analysis_store.record_path_for("riksarkivet:R0000004", analyses_dir=tmp_path)
    assert single_path == tmp_path / "riksarkivet" / "R0000004.json"


def test_fetch_image_bytes_fallback_and_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    jpeg_bytes = _make_test_jpeg()
    requested_urls: list[str] = []

    class _FakeClient:
        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            requested_urls.append(url)
            req = httpx.Request("GET", url)
            if "/full/max/" in url:
                return httpx.Response(400, request=req)
            return httpx.Response(200, content=jpeg_bytes, request=req)

    monkeypatch.setattr(riksarkivet, "_http_client", lambda: _FakeClient())
    monkeypatch.setattr(riksarkivet, "_rate_limit", lambda _url: None)

    with cache_db.Cache(tmp_path) as cache:
        data1 = riksarkivet.fetch_image_bytes(
            "https://sok.riksarkivet.se/bildvisning/A0040396_00175",
            cache=cache,
        )
        assert data1 == jpeg_bytes
        assert requested_urls == [
            "https://lbiiif.riksarkivet.se/arkis!A0040396_00175/full/max/0/default.jpg",
            "https://lbiiif.riksarkivet.se/arkis!A0040396_00175/full/full/0/default.jpg",
        ]

        # Second call via IIIF URL should hit cache with zero extra HTTP requests.
        data2 = riksarkivet.fetch_image_bytes(
            "https://lbiiif.riksarkivet.se/arkis!A0040396_00175/full/full/0/default.jpg",
            cache=cache,
        )
        assert data2 == jpeg_bytes
        assert len(requested_urls) == 2


def test_fetch_image_bytes_403_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _ForbiddenClient:
        def __enter__(self) -> _ForbiddenClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            return httpx.Response(403, request=httpx.Request("GET", url))

    monkeypatch.setattr(riksarkivet, "_http_client", lambda: _ForbiddenClient())
    monkeypatch.setattr(riksarkivet, "_rate_limit", lambda _url: None)

    with cache_db.Cache(tmp_path) as cache:
        with pytest.raises(httpx.HTTPStatusError, match="110 years"):
            riksarkivet.fetch_image_bytes("A0040396_00175", cache=cache)


def test_fetch_riksarkivet_image_crop_and_server_routing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    jpeg_bytes = _make_test_jpeg(1000, 500)
    routed: list[str] = []

    def _fake_fetch(url_or_ref: str, *, cache: Any, refresh: bool = False) -> bytes:
        routed.append(url_or_ref)
        return jpeg_bytes

    monkeypatch.setattr(riksarkivet, "fetch_image_bytes", _fake_fetch)

    with cache_db.Cache(tmp_path) as cache:
        img = riksarkivet.fetch_riksarkivet_image(
            "https://sok.riksarkivet.se/bildvisning/A0040396_00175",
            cache=cache,
            crop_left=0.2,
            crop_top=0.1,
            crop_right=0.7,
            crop_bottom=0.6,
            max_width=400,
        )
        with PILImage.open(io.BytesIO(img.data)) as out_im:
            assert out_im.size == (400, 200)

    assert server._fetch_any_image_bytes("https://sok.riksarkivet.se/bildvisning/A0040396_00175") == jpeg_bytes
    assert server._fetch_any_image_bytes("A0040396_00175") == jpeg_bytes
    assert routed[-2:] == [
        "https://sok.riksarkivet.se/bildvisning/A0040396_00175",
        "A0040396_00175",
    ]
