from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PILImage

from suku_mcp import astia, cache_db

SAMPLE_VIEWER_URL = (
    "https://astia.narc.fi/uusiastia/viewer/?fileId=5737310671&aineistoId=3618604918"
)
SAMPLE_IMAGE_URL = (
    "https://astia.narc.fi/uusiastia/ws/getFile.php?fileId=5737310671&aineistoId=3618604918"
)


def _make_test_jpeg(width: int = 120, height: int = 80) -> bytes:
    img = PILImage.new("RGB", (width, height), color=(235, 230, 215))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_http_status_error_raises_tool_error_and_does_not_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _BadGatewayClient:
        def __enter__(self) -> _BadGatewayClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            return httpx.Response(502, request=httpx.Request("GET", url))

    monkeypatch.setattr(astia, "_http_client", lambda: _BadGatewayClient())
    monkeypatch.setattr(astia, "_rate_limit", lambda _url: None)

    with cache_db.Cache(tmp_path) as cache:
        with pytest.raises(ToolError, match=r"HTTP 502.*getFile\.php"):
            astia.fetch_image_bytes(SAMPLE_VIEWER_URL, cache=cache)

    assert list(tmp_path.glob("*.jpg")) == []


def test_request_error_raises_tool_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _TimeoutClient:
        def __enter__(self) -> _TimeoutClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=httpx.Request("GET", url))

    monkeypatch.setattr(astia, "_http_client", lambda: _TimeoutClient())
    monkeypatch.setattr(astia, "_rate_limit", lambda _url: None)

    with cache_db.Cache(tmp_path) as cache:
        with pytest.raises(ToolError, match=r"ReadTimeout.*getFile\.php"):
            astia.fetch_image_bytes(SAMPLE_VIEWER_URL, cache=cache)


def test_non_image_http_200_raises_tool_error_and_does_not_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _HtmlErrorClient:
        def __enter__(self) -> _HtmlErrorClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=b"<html><body>Temporary error</body></html>",
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(astia, "_http_client", lambda: _HtmlErrorClient())
    monkeypatch.setattr(astia, "_rate_limit", lambda _url: None)

    with cache_db.Cache(tmp_path) as cache:
        with pytest.raises(ToolError) as exc_info:
            astia.fetch_image_bytes(SAMPLE_VIEWER_URL, cache=cache)

    msg = str(exc_info.value)
    assert "invalid image data" in msg
    assert "text/html" in msg
    assert "Temporary error" in msg
    assert list(tmp_path.glob("*.jpg")) == []


def test_poisoned_cache_file_is_recovered_automatically(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    jpeg_bytes = _make_test_jpeg()
    requested_urls: list[str] = []

    class _ValidImageClient:
        def __enter__(self) -> _ValidImageClient:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> httpx.Response:
            requested_urls.append(url)
            return httpx.Response(
                200,
                headers={"content-type": "image/jpeg"},
                content=jpeg_bytes,
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(astia, "_http_client", lambda: _ValidImageClient())
    monkeypatch.setattr(astia, "_rate_limit", lambda _url: None)

    cache_file = tmp_path / astia._cache_filename(SAMPLE_IMAGE_URL, ".jpg")
    cache_file.write_bytes(b"<html><body>stale poisoned payload</body></html>")

    with cache_db.Cache(tmp_path) as cache:
        data1 = astia.fetch_image_bytes(SAMPLE_VIEWER_URL, cache=cache, refresh=False)
        assert data1 == jpeg_bytes
        assert requested_urls == [SAMPLE_IMAGE_URL]
        assert cache_file.read_bytes() == jpeg_bytes

        # Subsequent call should hit the repaired cache without another HTTP request.
        data2 = astia.fetch_image_bytes(SAMPLE_VIEWER_URL, cache=cache, refresh=False)
        assert data2 == jpeg_bytes
        assert len(requested_urls) == 1


def test_tool_wrappers_convert_value_error_to_tool_error(tmp_path: Path) -> None:
    mcp = MCPServer("test-astia")
    with cache_db.Cache(tmp_path) as cache:
        astia.register_tools(mcp, cache=cache)

        with pytest.raises(ToolError, match="non-empty"):
            asyncio.run(mcp.call_tool("astia_search", {"query": ""}))

        with pytest.raises(ToolError, match="aineistoId"):
            asyncio.run(mcp.call_tool("astia_list", {"url_or_id": "bad"}))

        with pytest.raises(ToolError, match="Crop coordinates"):
            asyncio.run(
                mcp.call_tool(
                    "astia_fetch_image",
                    {"url_or_ref": SAMPLE_VIEWER_URL, "crop_left": 0.8, "crop_right": 0.2},
                )
            )
