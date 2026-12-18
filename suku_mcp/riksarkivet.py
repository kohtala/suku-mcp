from __future__ import annotations

import hashlib
import io
import re
import time
from urllib.parse import unquote, urlparse

import httpx
from mcp.server.mcpserver import Image, MCPServer
from PIL import Image as PILImage

from . import cache_db

RIKSARKIVET_VIEWER_TEMPLATE = "https://sok.riksarkivet.se/bildvisning/{bild_id}"
RIKSARKIVET_IIIF_MAX_TEMPLATE = (
    "https://lbiiif.riksarkivet.se/arkis!{bild_id}/full/max/0/default.jpg"
)
RIKSARKIVET_IIIF_FULL_TEMPLATE = (
    "https://lbiiif.riksarkivet.se/arkis!{bild_id}/full/full/0/default.jpg"
)
RIKSARKIVET_ALLOWED_HOSTS = ("sok.riksarkivet.se", "lbiiif.riksarkivet.se")

RIKSARKIVET_USER_AGENT = "suku-mcp/0.6 (personal research; Riksarkivet IIIF lookup)"
RIKSARKIVET_MIN_REQUEST_INTERVAL_SEC = 1.5

_BILD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,}$")
_BARE_BILD_ID_RE = re.compile(r"^[A-Za-z0-9]+_\d+$")

_last_host_request_ts: dict[str, float] = {}


def _rate_limit(url: str) -> None:
    host = urlparse(url).netloc.lower() or "default"
    now = time.monotonic()
    last = _last_host_request_ts.get(host, 0.0)
    elapsed = now - last
    if elapsed < RIKSARKIVET_MIN_REQUEST_INTERVAL_SEC:
        time.sleep(RIKSARKIVET_MIN_REQUEST_INTERVAL_SEC - elapsed)
    _last_host_request_ts[host] = time.monotonic()


def _http_client() -> httpx.Client:
    """Create an HTTPX client for Riksarkivet IIIF (never sends SSHY credentials)."""
    return httpx.Client(
        auth=None,
        headers={"User-Agent": RIKSARKIVET_USER_AGENT},
        follow_redirects=True,
        timeout=60.0,
    )


def _cache_filename(key: str, ext: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return f"riksarkivet_{digest}{ext}"


def parse_bild_id(url_or_ref: str) -> str | None:
    """Extract a Riksarkivet bildvisning ID (e.g. 'A0040396_00175') if recognized."""
    cleaned = url_or_ref.strip()
    if not cleaned:
        return None

    if cleaned.lower().startswith("riksarkivet:"):
        candidate = cleaned.split(":", 1)[1].strip()
        if candidate.lower().startswith("arkis!"):
            candidate = candidate.split("!", 1)[1].strip()
        if _BILD_ID_RE.match(candidate):
            return candidate
        return None

    if cleaned.lower().startswith("arkis!"):
        candidate = cleaned.split("!", 1)[1].split("/", 1)[0].strip()
        if _BILD_ID_RE.match(candidate):
            return candidate
        return None

    if _BARE_BILD_ID_RE.match(cleaned):
        return cleaned

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    path = unquote(parsed.path or "")

    if host == "sok.riksarkivet.se":
        m = re.match(r"^/bildvisning/([A-Za-z0-9][A-Za-z0-9_-]{2,})/?$", path)
        if m:
            return m.group(1)
        return None

    if host == "lbiiif.riksarkivet.se":
        m = re.match(r"^/arkis!([A-Za-z0-9][A-Za-z0-9_-]{2,})(?:/.*)?$", path, flags=re.IGNORECASE)
        if m:
            return m.group(1)
        return None

    return None


def viewer_url_for(bild_id: str) -> str:
    return RIKSARKIVET_VIEWER_TEMPLATE.format(bild_id=bild_id)


def _resolve_iiif_candidates(url_or_ref: str) -> tuple[str, list[str]]:
    """Return (cache_key, candidate_image_urls) for a Riksarkivet reference or IIIF URL."""
    cleaned = url_or_ref.strip()
    bild_id = parse_bild_id(cleaned)
    if bild_id:
        return (
            viewer_url_for(bild_id),
            [
                RIKSARKIVET_IIIF_MAX_TEMPLATE.format(bild_id=bild_id),
                RIKSARKIVET_IIIF_FULL_TEMPLATE.format(bild_id=bild_id),
            ],
        )

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme in ("http", "https") and host == "lbiiif.riksarkivet.se":
        path = parsed.path or ""
        if re.search(r"\.(?:jpg|jpeg|png)$", path, flags=re.IGNORECASE):
            return cleaned, [cleaned]
        base = cleaned.rstrip("/")
        if base.endswith("/info.json"):
            base = base[: -len("/info.json")]
        return (
            base,
            [
                f"{base}/full/max/0/default.jpg",
                f"{base}/full/full/0/default.jpg",
            ],
        )

    raise ValueError(
        f"Could not parse Riksarkivet image reference from {url_or_ref!r}. "
        "Pass a sok.riksarkivet.se/bildvisning/<id> URL, lbiiif.riksarkivet.se URL, "
        "'riksarkivet:<id>', or a bare bildvisning ID like 'A0040396_00175'."
    )


def fetch_image_bytes(
    url_or_ref: str,
    *,
    cache: cache_db.Cache,
    refresh: bool = False,
) -> bytes:
    """Fetch and cache raw JPEG bytes for a Riksarkivet bildvisning or IIIF URL."""
    cache_key, candidates = _resolve_iiif_candidates(url_or_ref)
    fname = _cache_filename(cache_key, ".jpg")
    fpath = cache.path_for(fname)

    if not refresh and fpath.exists():
        mtime = fpath.stat().st_mtime
        cache.ensure_registered(fname, cache_key, ".jpg", mtime, title="riksarkivet_image")
        return fpath.read_bytes()

    last_error: Exception | None = None
    for idx, img_url in enumerate(candidates):
        _rate_limit(img_url)
        with _http_client() as client:
            resp = client.get(img_url)
            if resp.status_code == 403:
                raise httpx.HTTPStatusError(
                    "Riksarkivet IIIF returned 403 Forbidden. Riksarkivet only exposes "
                    "open-licensed records older than 110 years (free of GDPR/confidentiality "
                    f"restrictions) via IIIF: {img_url}",
                    request=resp.request,
                    response=resp,
                )
            if resp.status_code in (400, 404) and idx + 1 < len(candidates):
                last_error = httpx.HTTPStatusError(
                    f"HTTP {resp.status_code} for {img_url}",
                    request=resp.request,
                    response=resp,
                )
                continue
            resp.raise_for_status()
            data = resp.content
            now = cache.write_atomic(fname, data)
            cache.record_entry(fname, cache_key, ".jpg", now, title="riksarkivet_image")
            return data

    assert last_error is not None
    raise last_error


def fetch_riksarkivet_image(
    url_or_ref: str,
    *,
    cache: cache_db.Cache,
    crop_left: float = 0.0,
    crop_top: float = 0.0,
    crop_right: float = 1.0,
    crop_bottom: float = 1.0,
    max_width: int = 2000,
    refresh: bool = False,
) -> Image:
    """Fetch, cache, optionally crop/resize a Riksarkivet IIIF scan, and return an MCP Image."""
    if not (0.0 <= crop_left < crop_right <= 1.0 and 0.0 <= crop_top < crop_bottom <= 1.0):
        raise ValueError(
            "Crop coordinates must satisfy 0.0 <= crop_left < crop_right <= 1.0 "
            "and 0.0 <= crop_top < crop_bottom <= 1.0."
        )
    if max_width < 100 or max_width > 6000:
        raise ValueError("max_width must be between 100 and 6000.")

    raw = fetch_image_bytes(url_or_ref, cache=cache, refresh=refresh)

    with PILImage.open(io.BytesIO(raw)) as im:
        im = im.convert("RGB")
        w, h = im.size
        if (crop_left, crop_top, crop_right, crop_bottom) != (0.0, 0.0, 1.0, 1.0):
            box = (
                int(round(crop_left * w)),
                int(round(crop_top * h)),
                int(round(crop_right * w)),
                int(round(crop_bottom * h)),
            )
            im = im.crop(box)
        if im.width > max_width:
            ratio = max_width / float(im.width)
            new_h = max(1, int(round(im.height * ratio)))
            im = im.resize((max_width, new_h), PILImage.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=88)
        return Image(data=out.getvalue(), format="jpeg")


def register_tools(mcp: MCPServer, *, cache: cache_db.Cache) -> None:
    """Register Riksarkivet IIIF image MCP tools on the given MCPServer."""

    @mcp.tool()
    def riksarkivet_fetch_image(
        url_or_ref: str,
        crop_left: float = 0.0,
        crop_top: float = 0.0,
        crop_right: float = 1.0,
        crop_bottom: float = 1.0,
        max_width: int = 2000,
        refresh: bool = False,
    ) -> Image:
        """
        Fetch a Swedish National Archives (Riksarkivet) digitized scan via IIIF (cached locally)
        and optionally crop it. Accepts a `sok.riksarkivet.se/bildvisning/<id>` URL,
        `lbiiif.riksarkivet.se` URL, `riksarkivet:<id>`, or bare bildvisning ID (e.g. `A0040396_00175`).

        Use the same two-pass zoom workflow as `fetch_image` and `astia_fetch_image`:
        1. Full page `(0.0, 0.0, 1.0, 1.0)` first to inspect layout.
        2. Tight crop at `max_width=2000` (or `transcribe_crop` on single lines) to verify
           names, dates, and text before citing or saving.
        Save verified transcriptions with `save_page_analysis` using the `bildvisning` URL as
        `source_id` (stored under `analyses/riksarkivet/`).
        """
        return fetch_riksarkivet_image(
            url_or_ref,
            cache=cache,
            crop_left=crop_left,
            crop_top=crop_top,
            crop_right=crop_right,
            crop_bottom=crop_bottom,
            max_width=max_width,
            refresh=refresh,
        )
