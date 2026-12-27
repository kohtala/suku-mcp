from __future__ import annotations

import hashlib
import io
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PILImage, UnidentifiedImageError

from . import analysis_store, cache_db

DIGIHAKEMISTO_BASE_URL = "https://digihakemisto.net"
ASTIA_VIEWER_TEMPLATE = (
    "https://astia.narc.fi/uusiastia/viewer/?fileId={file_id}&aineistoId={aineisto_id}"
)
ASTIA_IMAGE_TEMPLATE = (
    "https://astia.narc.fi/uusiastia/ws/getFile.php?fileId={file_id}&aineistoId={aineisto_id}"
)
ASTIA_CARD_TEMPLATE = "https://astia.narc.fi/uusiastia/kortti_aineisto.html?id={aineisto_id}"

ASTIA_USER_AGENT = "suku-mcp/0.6 (personal research; Digihakemisto/Astia lookup)"
ASTIA_MIN_REQUEST_INTERVAL_SEC = 1.5
ASTIA_INDEX_TTL_SEC = float(os.environ.get("ASTIA_TTL_HOURS", "168")) * 3600.0  # 7 days
ASTIA_SEARCH_TTL_SEC = float(os.environ.get("ASTIA_SEARCH_TTL_HOURS", "24")) * 3600.0  # 24 hours

SHORTCUT_COLLECTIONS: dict[str, tuple[str, str]] = {
    "say": ("1585519449", "Suomen asutuksen yleisluettelo -arkisto (SAY)"),
    "henkikirjat": ("query:läänin henkikirjat", "Läänin henkikirjat"),
    "voudintilit": (
        "query:voutikuntien,läänin tilejä,yleisiä asiakirjoja,vanhan suomen tilejä",
        "Voudin- ja läänintilit",
    ),
    "tuomiokirjat": ("query:tuomiokunnan,tuomiokirjat,domsaga*", "Tuomiokirjat"),
    "seurakunnat": ("query:*seurakun*, *församl*", "Seurakunnat"),
}

_last_host_request_ts: dict[str, float] = {}


class AstiaSearchItem(TypedDict):
    aineisto_id: str
    title: str
    url: str
    astia_url: str
    digitized: bool


class AstiaSearchResult(TypedDict):
    query: str
    total_matches: int
    truncated: bool
    items: list[AstiaSearchItem]


def _rate_limit(url: str) -> None:
    host = urlparse(url).netloc.lower() or "default"
    now = time.monotonic()
    last = _last_host_request_ts.get(host, 0.0)
    elapsed = now - last
    if elapsed < ASTIA_MIN_REQUEST_INTERVAL_SEC:
        time.sleep(ASTIA_MIN_REQUEST_INTERVAL_SEC - elapsed)
    _last_host_request_ts[host] = time.monotonic()


def _http_client() -> httpx.Client:
    """Create an HTTPX client for Digihakemisto/Astia (never sends SSHY credentials)."""
    return httpx.Client(
        auth=None,
        headers={"User-Agent": ASTIA_USER_AGENT},
        follow_redirects=True,
        timeout=60.0,
    )


def _cache_filename(key: str, ext: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return f"astia_{digest}{ext}"


def _validate_image_bytes(data: bytes, url: str, content_type: str = "") -> None:
    """Ensure downloaded bytes represent a readable image before caching or returning."""
    if not data:
        raise ToolError(f"Astia returned empty image response (0 bytes) for {url}.")
    try:
        with PILImage.open(io.BytesIO(data)) as im:
            im.verify()
    except (UnidentifiedImageError, OSError, PILImage.DecompressionBombError) as exc:
        details = [f"{len(data)} bytes"]
        if content_type:
            details.append(f"content-type: {content_type}")
        head = data[:200]
        is_textual = (
            content_type.lower().startswith(("text/", "application/json", "application/xml"))
            or head.lstrip().startswith((b"<", b"{", b"["))
            or (bool(head) and all(32 <= b < 127 or b in (9, 10, 13) for b in head))
        )
        if is_textual:
            preview = re.sub(r"\s+", " ", head.decode("utf-8", errors="replace")).strip()[:120]
            if preview:
                details.append(f"body preview: {preview!r}")
        raise ToolError(
            f"Astia returned invalid image data for {url} ({', '.join(details)}): "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _cached_get(
    url: str,
    *,
    cache: cache_db.Cache,
    kind: str,
    ext: str,
    ttl_sec: float | None,
    refresh: bool = False,
    post_data: dict[str, str] | None = None,
    validate: Callable[[bytes, str], None] | None = None,
) -> bytes:
    cache_key = url if post_data is None else f"POST:{url}?{sorted(post_data.items())}"
    fname = _cache_filename(cache_key, ext)
    fpath = cache.path_for(fname)

    if not refresh and fpath.exists():
        mtime = fpath.stat().st_mtime
        if ttl_sec is None or (time.time() - mtime) < ttl_sec:
            cached = fpath.read_bytes()
            valid_cached = True
            if validate is not None:
                try:
                    validate(cached, "")
                except ToolError:
                    # Previously cached error/corrupt payload; fall through to re-fetch.
                    valid_cached = False
            if valid_cached:
                cache.ensure_registered(fname, url, ext, mtime, title=kind)
                return cached

    _rate_limit(url)
    # Only ToolError text reaches the client; any other exception is reported
    # as a bare "Error executing tool <name>" by the MCP SDK.
    try:
        with _http_client() as client:
            if post_data is not None:
                resp = client.post(url, data=post_data)
            else:
                resp = client.get(url)
            resp.raise_for_status()
            data = resp.content
            content_type = resp.headers.get("content-type", "")
    except httpx.HTTPStatusError as exc:
        raise ToolError(
            f"Astia/Digihakemisto request failed: HTTP {exc.response.status_code} for {url}"
        ) from exc
    except httpx.RequestError as exc:
        raise ToolError(
            f"Astia/Digihakemisto request failed ({type(exc).__name__}: {exc}) for {url}"
        ) from exc

    if validate is not None:
        validate(data, content_type)

    now = cache.write_atomic(fname, data)
    cache.record_entry(fname, url, ext, now, title=kind)
    return data


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _matches_tokens(haystack: str, filter_text: str) -> bool:
    tokens = [t for t in filter_text.lower().split() if t]
    if not tokens:
        return True
    low = haystack.lower()
    return all(tok in low for tok in tokens)


def parse_aineisto_id(url_or_id: str) -> str:
    """Extract numeric aineistoId from a Digihakemisto URL, Astia URL, or bare ID."""
    cleaned = url_or_id.strip()
    if cleaned.lower() in SHORTCUT_COLLECTIONS:
        target, _ = SHORTCUT_COLLECTIONS[cleaned.lower()]
        if target.isdigit():
            return target
    if cleaned.isdigit():
        return cleaned
    parsed = urlparse(cleaned)
    qs = parse_qs(parsed.query)
    for key in ("aineistoId", "id"):
        if key in qs and qs[key][0].strip().isdigit():
            return qs[key][0].strip()
    m = re.search(r"/(?:aineisto|item)/(\d+)", cleaned)
    if m:
        return m.group(1)
    raise ValueError(
        f"Could not extract numeric aineistoId from {url_or_id!r}. "
        "Pass a Digihakemisto /aineisto/<id> URL, Astia URL, bare ID, or 'say'."
    )


def parse_item_ids(url_or_ref: str) -> tuple[str, str]:
    """Extract (aineisto_id, file_id) from a Digihakemisto /item/ or Astia viewer/getFile URL."""
    cleaned = url_or_ref.strip()
    m = re.search(r"/item/(\d+)/(\d+)", cleaned)
    if m:
        return m.group(1), m.group(2)
    parsed = urlparse(cleaned)
    qs = parse_qs(parsed.query)
    if "aineistoId" in qs and "fileId" in qs:
        aid = qs["aineistoId"][0].strip()
        fid = qs["fileId"][0].strip()
        if aid.isdigit() and fid.isdigit():
            return aid, fid
    raise ValueError(
        f"Could not extract (aineistoId, fileId) from {url_or_ref!r}. "
        "Pass a Digihakemisto /item/<aineistoId>/<fileId>/<page> URL or an Astia viewer URL."
    )


def search_collections(
    query: str,
    *,
    cache: cache_db.Cache,
    filter_text: str = "",
    limit: int = 100,
    refresh: bool = False,
) -> AstiaSearchResult:
    """Search Digihakemisto / National Archives (Astia) top-level collections."""
    q = query.strip()
    if not q:
        raise ValueError("query must be non-empty (e.g. 'say', 'Ilmajoen', 'läänin henkikirjat').")

    low = q.lower()
    if low in SHORTCUT_COLLECTIONS:
        target, label = SHORTCUT_COLLECTIONS[low]
        if target.isdigit():
            return {
                "query": q,
                "total_matches": 1,
                "truncated": False,
                "items": [
                    {
                        "aineisto_id": target,
                        "title": label,
                        "url": f"{DIGIHAKEMISTO_BASE_URL}/aineisto/{target}",
                        "astia_url": ASTIA_CARD_TEMPLATE.format(aineisto_id=target),
                        "digitized": True,
                    }
                ],
            }
        q = target.removeprefix("query:")

    raw = _cached_get(
        f"{DIGIHAKEMISTO_BASE_URL}/haku",
        cache=cache,
        kind="astia_search",
        ext=".html",
        ttl_sec=ASTIA_SEARCH_TTL_SEC,
        refresh=refresh,
        post_data={"query": q},
    )
    soup = BeautifulSoup(raw.decode("utf-8", errors="replace"), "html.parser")
    seen: set[str] = set()
    items: list[AstiaSearchItem] = []

    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        m = re.match(r"^/aineisto/(\d+)$", href)
        if not m:
            continue
        aid = m.group(1)
        if aid in seen:
            continue
        seen.add(aid)
        title = _clean_text(a.get_text(" ", strip=True))
        if not title:
            continue
        digitized = bool(a.find("b") or a.find("strong") or (a.parent and a.parent.name in ("b", "strong")))
        url = f"{DIGIHAKEMISTO_BASE_URL}{href}"
        if not _matches_tokens(f"{title} {aid}", filter_text):
            continue
        items.append(
            {
                "aineisto_id": aid,
                "title": title,
                "url": url,
                "astia_url": ASTIA_CARD_TEMPLATE.format(aineisto_id=aid),
                "digitized": digitized,
            }
        )

    total = len(items)
    truncated = total > limit
    return {
        "query": query,
        "total_matches": total,
        "truncated": truncated,
        "items": items[:limit],
    }


def list_collection(
    url_or_id: str,
    *,
    cache: cache_db.Cache,
    filter_text: str = "",
    limit: int = 200,
    refresh: bool = False,
) -> dict[str, Any]:
    """List child sub-collections or digitized page rows of a Digihakemisto/Astia unit."""
    aid = parse_aineisto_id(url_or_id)
    page_url = f"{DIGIHAKEMISTO_BASE_URL}/aineisto/{aid}"
    raw = _cached_get(
        page_url,
        cache=cache,
        kind="astia_index",
        ext=".html",
        ttl_sec=ASTIA_INDEX_TTL_SEC,
        refresh=refresh,
    )
    soup = BeautifulSoup(raw.decode("utf-8", errors="replace"), "html.parser")

    title_tag = soup.find("title")
    heading = _clean_text(title_tag.get_text(" ", strip=True)) if title_tag else f"Aineisto {aid}"
    h1 = soup.find(["h1", "h2", "h3"])
    if h1 and _clean_text(h1.get_text(" ", strip=True)):
        heading = _clean_text(h1.get_text(" ", strip=True))

    breadcrumbs: list[dict[str, str]] = []
    breadcrumb_ids: set[str] = {aid}

    # Check if this unit has digitized /item/ pages.
    # Digihakemisto HTML often omits closing </tr> and </td> tags, which causes html.parser
    # to nest subsequent rows. Split raw HTML on <tr ...> boundaries so each row is isolated.
    html_text = raw.decode("utf-8", errors="replace")
    page_rows: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    tr_chunks = re.split(r"(?i)<tr\b[^>]*>", html_text)
    for chunk in tr_chunks[1:]:
        row_html = re.split(r"(?i)</table\b", chunk, maxsplit=1)[0]
        m = re.search(r'href=["\'](/item/(\d+)/(\d+)/(\d+)[^"\']*)["\']', row_html)
        if not m:
            continue
        href, unit_id, file_id, img_num = m.group(1), m.group(2), m.group(3), m.group(4)
        if file_id in seen_files:
            continue
        seen_files.add(file_id)

        td_chunks = re.split(r"(?i)<td\b[^>]*>", row_html)[1:]
        cells = [
            _clean_text(BeautifulSoup(re.split(r"(?i)</(?:td|tr)\b", c, maxsplit=1)[0], "html.parser").get_text(" ", strip=True))
            for c in td_chunks
        ]
        page_label = cells[1] if len(cells) >= 2 else ""
        description = " | ".join(c for c in cells[2:] if c) if len(cells) >= 3 else ""
        viewer_url = ASTIA_VIEWER_TEMPLATE.format(file_id=file_id, aineisto_id=unit_id)
        item_url = urljoin(DIGIHAKEMISTO_BASE_URL, href)
        image_url = ASTIA_IMAGE_TEMPLATE.format(file_id=file_id, aineisto_id=unit_id)

        haystack = f"{img_num} {page_label} {description} {file_id}"
        if not _matches_tokens(haystack, filter_text):
            continue

        row_dict: dict[str, Any] = {
            "image_num": int(img_num),
            "page": page_label,
            "description": description,
            "file_id": file_id,
            "item_url": item_url,
            "astia_viewer_url": viewer_url,
            "image_url": image_url,
        }
        saved = analysis_store.get_analysis(viewer_url)
        if saved:
            row_dict["saved_analyses_count"] = len(saved.get("analyses", []))
        page_rows.append(row_dict)

    if page_rows:
        # Collect breadcrumbs (links to parent /aineisto/<id> appearing before the table)
        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            m = re.match(r"^/aineisto/(\d+)$", href)
            if m and m.group(1) not in breadcrumb_ids:
                breadcrumb_ids.add(m.group(1))
                breadcrumbs.append(
                    {
                        "aineisto_id": m.group(1),
                        "title": _clean_text(a.get_text(" ", strip=True)),
                        "url": f"{DIGIHAKEMISTO_BASE_URL}{href}",
                    }
                )
        total = len(page_rows)
        return {
            "aineisto_id": aid,
            "page_url": page_url,
            "astia_url": ASTIA_CARD_TEMPLATE.format(aineisto_id=aid),
            "page_type": "pages",
            "heading": heading,
            "breadcrumbs": breadcrumbs,
            "total_matches": total,
            "truncated": total > limit,
            "items": page_rows[:limit],
        }

    # Otherwise, this is a collection/series page listing child /aineisto/<id> entries
    children: list[dict[str, Any]] = []
    seen_children: set[str] = {aid}
    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        m = re.match(r"^/aineisto/(\d+)$", href)
        if not m:
            continue
        child_id = m.group(1)
        if child_id in seen_children:
            continue
        seen_children.add(child_id)
        title = _clean_text(a.get_text(" ", strip=True))
        if not title:
            continue
        # Detect if link is in the breadcrumb trail (usually inside a parent/header before main list)
        parent_text = _clean_text(a.parent.get_text(" ", strip=True)) if a.parent else title
        full_label = title
        if parent_text != title and len(parent_text) < 200 and parent_text.startswith(title):
            full_label = parent_text
        if not _matches_tokens(f"{full_label} {child_id}", filter_text):
            continue
        children.append(
            {
                "aineisto_id": child_id,
                "title": full_label,
                "url": f"{DIGIHAKEMISTO_BASE_URL}{href}",
                "astia_url": ASTIA_CARD_TEMPLATE.format(aineisto_id=child_id),
            }
        )

    total = len(children)
    return {
        "aineisto_id": aid,
        "page_url": page_url,
        "astia_url": ASTIA_CARD_TEMPLATE.format(aineisto_id=aid),
        "page_type": "collections",
        "heading": heading,
        "total_matches": total,
        "truncated": total > limit,
        "items": children[:limit],
    }


def fetch_image_bytes(
    url_or_ref: str,
    *,
    cache: cache_db.Cache,
    refresh: bool = False,
) -> bytes:
    """Fetch and cache raw JPEG bytes for an Astia/Digihakemisto item URL or reference."""
    aineisto_id, file_id = parse_item_ids(url_or_ref)
    img_url = ASTIA_IMAGE_TEMPLATE.format(file_id=file_id, aineisto_id=aineisto_id)
    return _cached_get(
        img_url,
        cache=cache,
        kind="astia_image",
        ext=".jpg",
        ttl_sec=None,  # Immutable archival scan
        refresh=refresh,
        validate=lambda data, ct: _validate_image_bytes(data, img_url, ct),
    )


def fetch_astia_image(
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
    """Fetch, cache, optionally crop/resize an Astia JPEG scan, and return an MCP Image."""
    if not (0.0 <= crop_left < crop_right <= 1.0 and 0.0 <= crop_top < crop_bottom <= 1.0):
        raise ValueError(
            "Crop coordinates must satisfy 0.0 <= crop_left < crop_right <= 1.0 "
            "and 0.0 <= crop_top < crop_bottom <= 1.0."
        )
    if max_width < 100 or max_width > 6000:
        raise ValueError("max_width must be between 100 and 6000.")

    raw = fetch_image_bytes(url_or_ref, cache=cache, refresh=refresh)

    try:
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
    except (UnidentifiedImageError, OSError, PILImage.DecompressionBombError) as exc:
        raise ToolError(
            f"Failed to decode Astia image for {url_or_ref} "
            f"({type(exc).__name__}: {exc}). Retry with refresh=True."
        ) from exc


def register_tools(mcp: MCPServer, *, cache: cache_db.Cache) -> None:
    """Register Digihakemisto & Astia MCP tools on the given MCPServer."""

    @mcp.tool()
    def astia_search(
        query: str,
        filter_text: str = "",
        limit: int = 100,
        refresh: bool = False,
    ) -> AstiaSearchResult:
        """
        Search National Archives of Finland (Kansallisarkisto / Astia) collections via Digihakemisto.

        Built-in shortcuts for `query`:
        - `'say'`: Suomen asutuksen yleisluettelo (SAY, 1539-1809) — `id:1585519449`
        - `'henkikirjat'`: Läänin henkikirjat (poll-tax / census registers)
        - `'voudintilit'`: Voudin- ja läänintilit (1500s-1700s tax accounts)
        - `'tuomiokirjat'`: Tuomiokirjat (district court records)
        - `'seurakunnat'`: Parish archives

        Or pass any Astia search phrase (e.g. `'Ilmajoen'`, `'Pohjanmaan läänin henkikirjat'`).
        """
        try:
            return search_collections(
                query,
                cache=cache,
                filter_text=filter_text,
                limit=limit,
                refresh=refresh,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    def astia_list(
        url_or_id: str,
        filter_text: str = "",
        limit: int = 200,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """
        Browse a Digihakemisto/Astia collection, series, or digitized unit by URL or numeric ID
        (or shortcut `'say'`).

        - On collection/series pages: returns child `/aineisto/<id>` items (filterable by `filter_text`;
          use Finnish genitive stems like `'Ruove'` or `'Kälvi'` on SAY since collection titles use genitive).
        - On digitized unit pages: returns individual page rows (`image_num`, `page`, `description`
          with volunteer village/farm names, `item_url`, `astia_viewer_url`, `image_url`).
        """
        try:
            return list_collection(
                url_or_id,
                cache=cache,
                filter_text=filter_text,
                limit=limit,
                refresh=refresh,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    def astia_fetch_image(
        url_or_ref: str,
        crop_left: float = 0.0,
        crop_top: float = 0.0,
        crop_right: float = 1.0,
        crop_bottom: float = 1.0,
        max_width: int = 2000,
        refresh: bool = False,
    ) -> Image:
        """
        Fetch a National Archives (Astia) digitized scan (cached locally) and optionally crop it.
        Accepts a Digihakemisto `/item/<aineistoId>/<fileId>/<page>` URL or an Astia viewer/getFile URL.

        Use the same two-pass zoom workflow as `fetch_image`:
        1. Full page `(0.0, 0.0, 1.0, 1.0)` first to inspect layout.
        2. Tight crop at `max_width=2000` before transcribing SAY tables, henkikirjat, or court records.
        Save verified transcriptions with `save_page_analysis` using `astia_viewer_url` as `source_id`.
        """
        try:
            return fetch_astia_image(
                url_or_ref,
                cache=cache,
                crop_left=crop_left,
                crop_top=crop_top,
                crop_right=crop_right,
                crop_bottom=crop_bottom,
                max_width=max_width,
                refresh=refresh,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
