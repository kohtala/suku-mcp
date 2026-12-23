from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import time
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from bs4 import BeautifulSoup, Tag
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PILImage

from . import analysis_store, cache_db

MEMBER_ROOT_URL = "https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php"
MEMBER_CHURCH_ARCHIVES_URL = "https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php?type=1"
MEMBER_RECENT_ADDITIONS_URL = "https://www.sukuhistoria.fi/sshy/sivut/jasenille/naytakuukausi.php"
PUBLIC_CHURCH_ARCHIVES_URL = (
    "https://www.sukuhistoria.fi/sshy/kirjat/Kirkonkirjat/arkisto/paikkakunnittain.htm"
)

# Default TTLs for HTML pages (images do not expire automatically):
# - Level 1-3 index pages & parish searches: 24 hours
# - Level 4-5 book pages (book image list, viewer HTML): 7 days (168 hours)
INDEX_TTL_SEC = float(os.environ.get("SSHY_INDEX_TTL_HOURS", "24")) * 3600.0
BOOK_TTL_SEC = float(os.environ.get("SSHY_BOOK_TTL_HOURS", "168")) * 3600.0

USER_AGENT = "suku-mcp/0.5 (personal research)"
MIN_REQUEST_INTERVAL_SEC = 1.5
_last_request_ts: float = 0.0


class ViewerInfo(TypedDict, total=False):
    viewer_url: str
    heading: str
    image_url: str
    citation: str
    prev_url: str
    next_url: str
    book_url: str
    parish_url: str
    saved_analyses: list[analysis_store.AnalysisSummary]


class PageListing(TypedDict, total=False):
    page_url: str
    page_type: str
    heading: str
    headers: list[str]
    total_matches: int
    truncated: bool
    items: list[dict[str, Any]]
    viewer: ViewerInfo


class CommentSearchMatch(TypedDict):
    book_heading: str
    book_note: str
    image: str
    page: str
    comment: str
    url: str


class CommentSearchResult(TypedDict):
    parish_url: str
    comment_query: str
    book_filter: str
    total_matches: int
    truncated: bool
    items: list[CommentSearchMatch]


def _cache_filename(cache_id: str, suffix: str) -> str:
    key = hashlib.sha256(cache_id.encode("utf-8")).hexdigest()
    return f"{key}{suffix}"


def _ttl_for(url: str, suffix: str) -> float | None:
    """Return max cache age in seconds based on st_mtime, or None if immutable (.jpg)."""
    if suffix != ".html":
        return None
    qs = parse_qs(urlparse(url).query)
    if "bid" in qs:
        return BOOK_TTL_SEC
    return INDEX_TTL_SEC


def _record_cache_title(
    cache: cache_db.Cache,
    cache_id: str,
    suffix: str,
    title: str,
) -> None:
    cache.record_title(_cache_filename(cache_id, suffix), title)


def _get_client() -> httpx.Client:
    """Create an HTTPX client using SSHY_USER/SSHY_PASS env vars or ~/.netrc."""
    user = os.environ.get("SSHY_USER")
    password = os.environ.get("SSHY_PASS")
    auth: httpx.Auth | None
    if user and password:
        auth = httpx.BasicAuth(user, password)
    else:
        netrc_path = Path(os.environ.get("NETRC", Path.home() / ".netrc"))
        auth = httpx.NetRCAuth(str(netrc_path)) if netrc_path.is_file() else None
    return httpx.Client(
        auth=auth,
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
        timeout=30.0,
    )


def _rate_limit() -> None:
    global _last_request_ts
    elapsed = time.monotonic() - _last_request_ts
    if elapsed < MIN_REQUEST_INTERVAL_SEC:
        time.sleep(MIN_REQUEST_INTERVAL_SEC - elapsed)
    _last_request_ts = time.monotonic()


def _raise_for_status_with_hint(resp: httpx.Response, url: str) -> None:
    # Only ToolError text reaches the client; any other exception is reported
    # as a bare "Error executing tool <name>" by the MCP SDK.
    if resp.status_code == 401:
        raise ToolError(
            f"HTTP 401 Unauthorized for SSHY member URL {url}. "
            "Configure SSHY member credentials in ~/.netrc (machine www.sukuhistoria.fi) "
            "or SSHY_USER/SSHY_PASS env vars, or fall back to the public archive index at "
            f"{PUBLIC_CHURCH_ARCHIVES_URL}."
        )
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise ToolError(f"SSHY request failed: HTTP {resp.status_code} for {url}") from exc


def _cached_get_bytes(
    url: str,
    suffix: str,
    *,
    cache: cache_db.Cache,
    refresh: bool = False,
) -> bytes:
    filename = _cache_filename(url, suffix)
    cache_path = cache.path_for(filename)
    exists = cache_path.exists()

    if exists and not refresh:
        mtime = cache_path.stat().st_mtime
        ttl = _ttl_for(url, suffix)
        if ttl is None or (time.time() - mtime) <= ttl:
            cache.ensure_registered(filename, url, suffix, mtime)
            return cache_path.read_bytes()

    cond_headers = cache.get_conditional_headers(filename) if exists else {}

    _rate_limit()
    with _get_client() as client:
        resp = client.get(url, headers=cond_headers)
        if resp.status_code == 304 and exists:
            os.utime(cache_path, None)
            now = cache_path.stat().st_mtime
            cache.record_entry(
                filename,
                url,
                suffix,
                now,
                etag=resp.headers.get("etag", ""),
                last_modified=resp.headers.get("last-modified", ""),
            )
            return cache_path.read_bytes()

        _raise_for_status_with_hint(resp, url)
        data = resp.content
        etag = resp.headers.get("etag", "")
        last_modified = resp.headers.get("last-modified", "")

    now = cache.write_atomic(filename, data)
    cache.record_entry(filename, url, suffix, now, etag=etag, last_modified=last_modified)
    return data


def _cached_post_html(
    url: str,
    form_data: dict[str, str],
    *,
    cache: cache_db.Cache,
    refresh: bool = False,
) -> bytes:
    encoded_form = urlencode(sorted(form_data.items()))
    cache_id = f"POST:{url}?{encoded_form}"
    filename = _cache_filename(cache_id, ".html")
    cache_path = cache.path_for(filename)

    if cache_path.exists() and not refresh:
        mtime = cache_path.stat().st_mtime
        if (time.time() - mtime) <= INDEX_TTL_SEC:
            cache.ensure_registered(filename, cache_id, ".html", mtime)
            return cache_path.read_bytes()

    _rate_limit()
    with _get_client() as client:
        resp = client.post(url, data=form_data)
        _raise_for_status_with_hint(resp, url)
        data = resp.content

    now = cache.write_atomic(filename, data)
    cache.record_entry(filename, cache_id, ".html", now)
    return data


def _decode_html(raw: bytes) -> str:
    """Decode HTML bytes, handling SSHY's UTF-8 pages with occasional truncated anchor bytes."""
    head = raw[:2048].decode("ascii", errors="ignore").lower()
    if any(cs in head for cs in ("iso-8859-1", "latin-1", "latin1", "windows-1252")):
        return raw.decode("windows-1252", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        utf8_text = raw.decode("utf-8", errors="replace")
        valid_non_ascii = sum(1 for ch in utf8_text if ord(ch) > 127 and ch != "\ufffd")
        replacements = utf8_text.count("\ufffd")
        if valid_non_ascii >= replacements:
            return utf8_text
        return raw.decode("windows-1252", errors="replace")


def _clean_text(node: Tag | None) -> str:
    if node is None:
        return ""
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def _resolve_url(base_url: str, href: str) -> str:
    return str(httpx.URL(base_url).join(href))


def _matches_filter(filter_text: str, *fields: str) -> bool:
    tokens = filter_text.lower().split()
    if not tokens:
        return True
    haystack = " ".join(f for f in fields if f).lower()
    return all(tok in haystack for tok in tokens)


def _leaf_tables(soup: BeautifulSoup) -> list[Tag]:
    """Return innermost tables (tables that do not wrap another table)."""
    return [t for t in soup.find_all("table") if not t.find("table")]


def _find_data_table(soup: BeautifulSoup) -> tuple[Tag | None, str]:
    """Find the primary SSHY data table and its CSS class hint."""
    leaves = _leaf_tables(soup)
    for cls in ("hakemisto", "paperi"):
        for tbl in leaves:
            classes = tbl.get("class") or []
            if cls in classes:
                return tbl, cls

    best_table: Tag | None = None
    best_count = 0
    for tbl in leaves:
        classes = tbl.get("class") or []
        if "otsikko" in classes or "otsake" in classes:
            continue
        linked_rows = sum(1 for tr in tbl.find_all("tr") if tr.find("a", href=True))
        if linked_rows > best_count:
            best_count = linked_rows
            best_table = tbl
    return best_table, ""


def _extract_heading(soup: BeautifulSoup) -> str:
    otsake = soup.find("table", class_="otsake")
    if otsake is not None:
        text = _clean_text(otsake)
        if text:
            return text
    for tag_name in ("h2", "h1", "h3", "title"):
        tag = soup.find(tag_name)
        text = _clean_text(tag)
        if text:
            return text
    return ""


def _parse_viewer_soup(viewer_url: str, soup: BeautifulSoup) -> ViewerInfo:
    info: ViewerInfo = {
        "viewer_url": viewer_url,
        "heading": _extract_heading(soup),
    }

    img = soup.find("img", id="bookimage")
    if img is None:
        for candidate in soup.find_all("img", src=True):
            src = str(candidate["src"])
            if "/kuvat/" in src.lower() or src.lower().endswith((".jpg", ".jpeg", ".png")):
                img = candidate
                break
    if img is not None and img.get("src"):
        info["image_url"] = _resolve_url(viewer_url, str(img["src"]))

    parsed_current = urlparse(viewer_url)
    current_qs = parse_qs(parsed_current.query)
    current_pnum: int | None = None
    if "pnum" in current_qs:
        try:
            current_pnum = int(current_qs["pnum"][0])
        except ValueError:
            current_pnum = None

    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        full = _resolve_url(viewer_url, href)
        text_lower = _clean_text(a).lower()
        qs = parse_qs(urlparse(full).query)

        if "reference.php" in href and "ref" in qs and "citation" not in info:
            try:
                raw_ref = base64.b64decode(qs["ref"][0]).decode("utf-8", errors="replace")
                info["citation"] = re.sub(r"\s+", " ", raw_ref).strip()
            except Exception:
                pass
            continue

        if "plid" in qs and "bid" not in qs and "parish_url" not in info:
            info["parish_url"] = full
            continue

        if "bid" in qs and "pnum" not in qs and "syotakommentti" not in href and "book_url" not in info:
            info["book_url"] = full
            continue

        if "bid" in qs and "pnum" in qs and "syotakommentti" not in href:
            try:
                target_pnum = int(qs["pnum"][0])
            except ValueError:
                target_pnum = None
            if text_lower in ("edellinen", "föregående", "previous") or (
                current_pnum is not None and target_pnum == current_pnum - 1
            ):
                info.setdefault("prev_url", full)
            elif text_lower in ("seuraava", "nästa", "next") or (
                current_pnum is not None and target_pnum == current_pnum + 1
            ):
                info.setdefault("next_url", full)

    return info


def _is_viewer_page(url: str, soup: BeautifulSoup) -> bool:
    if soup.find("img", id="bookimage") is not None:
        return True
    qs = parse_qs(urlparse(url).query)
    return "bid" in qs and "pnum" in qs


def _detect_level(url: str, table_cls: str, headers: list[str], sample_href: str) -> str:
    if table_cls == "hakemisto" or "pnum=" in sample_href:
        return "pages"
    if "?bid=" in sample_href or "&bid=" in sample_href or len(headers) >= 7:
        return "books"
    if "?plid=" in sample_href or "&plid=" in sample_href:
        return "parishes"
    if "?type=" in sample_href or "&type=" in sample_href:
        return "databases"
    qs = parse_qs(urlparse(url).query)
    if "bid" in qs:
        return "pages"
    if "plid" in qs:
        return "books"
    if "type" in qs:
        return "parishes"
    return "generic"


def _row_to_item(
    level: str,
    headers: list[str],
    cells: list[str],
    anchor_text: str,
    full_url: str,
) -> dict[str, Any]:
    def cell(idx: int) -> str:
        return cells[idx] if idx < len(cells) else ""

    if level == "databases":
        return {
            "database": cell(0),
            "material": cell(1) or anchor_text,
            "url": full_url,
        }
    if level == "parishes":
        return {
            "parish": cell(1) or anchor_text,
            "books": cell(0),
            "url": full_url,
        }
    if level == "books":
        return {
            "book": cell(1) or anchor_text,
            "years": cell(4),
            "comment": cell(2),
            "detail": cell(3),
            "source": cell(5),
            "archival_id": cell(6),
            "images": cell(0),
            "added": cell(7),
            "url": full_url,
        }
    if level == "pages":
        return {
            "image": cell(0) or anchor_text,
            "page": cell(1),
            "comment": cell(2),
            "url": full_url,
        }

    item: dict[str, Any] = {"title": anchor_text, "url": full_url}
    if headers and len(headers) == len(cells):
        item["columns"] = dict(zip(headers, cells))
    elif cells:
        item["row"] = cells
    return item


def fetch_image_bytes(
    image_or_viewer_url: str,
    *,
    cache: cache_db.Cache,
    refresh: bool = False,
) -> bytes:
    """Return raw cached image bytes, automatically resolving SSHY HTML viewer URLs."""
    qs = parse_qs(urlparse(image_or_viewer_url).query)
    if "bid" in qs and "pnum" in qs:
        viewer_html = _decode_html(_cached_get_bytes(image_or_viewer_url, ".html", cache=cache, refresh=refresh))
        info = _parse_viewer_soup(image_or_viewer_url, BeautifulSoup(viewer_html, "html.parser"))
        _record_cache_title(cache,
            image_or_viewer_url,
            ".html",
            info.get("citation") or info.get("heading", ""),
        )
        resolved = info.get("image_url")
        if not resolved:
            raise ValueError(f"Could not find record image on viewer page: {image_or_viewer_url}")
        data = _cached_get_bytes(resolved, ".jpg", cache=cache, refresh=refresh)
        if info.get("citation"):
            _record_cache_title(cache, resolved, ".jpg", info["citation"])
        return data

    raw = _cached_get_bytes(image_or_viewer_url, ".jpg", cache=cache, refresh=refresh)
    head = raw[:256].lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
        info = _parse_viewer_soup(
            image_or_viewer_url,
            BeautifulSoup(_decode_html(raw), "html.parser"),
        )
        resolved = info.get("image_url")
        if not resolved:
            raise ValueError(f"URL returned HTML instead of an image: {image_or_viewer_url}")
        return _cached_get_bytes(resolved, ".jpg", cache=cache, refresh=refresh)
    return raw


def cached_viewer_metadata(
    canonical_source_id: str,
    *,
    cache: cache_db.Cache,
) -> tuple[str, str]:
    """Return (citation, image_url) for an SSHY viewer URL from the local cache, if known."""
    fname = _cache_filename(canonical_source_id, ".html")
    cached_html_path = cache.path_for(fname)
    citation = ""
    image_url = ""
    if cached_html_path.exists():
        try:
            info = _parse_viewer_soup(
                canonical_source_id,
                BeautifulSoup(_decode_html(cached_html_path.read_bytes()), "html.parser"),
            )
            citation = str(info.get("citation") or "")
            image_url = str(info.get("image_url") or "")
        except Exception:
            pass
    if not citation:
        citation = cache.get_title(fname)
    return citation, image_url


def register_tools(mcp: MCPServer, *, cache: cache_db.Cache) -> None:
    """Register SSHY navigation and image tools on the given MCPServer."""

    @mcp.tool()
    def list_links(
        page_url: str = MEMBER_ROOT_URL,
        filter_text: str = "",
        limit: int = 200,
        refresh: bool = False,
    ) -> PageListing:
        """
        Fetch an SSHY page (database list, parish list, book list, or book page index)
        and return structured table rows with full column context.

        Key entry-point URLs:
        - All member databases (default when `page_url` is omitted or empty):
          `https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php`
        - Finnish church archives (*Kirkonarkistot*) parish list directly (Level 2 shortcut):
          `https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php?type=1`
        - Other Level 2 collections: `?type=2` (Ingria), `?type=6` (Abroad), `?type=3` (poll-tax/census),
          `?type=4` (court records), `?type=5` (military regiments), or `naytakuukausi.php` (30-day additions).
        - Public unauthenticated church books fallback:
          `https://www.sukuhistoria.fi/sshy/kirjat/Kirkonkirjat/arkisto/paikkakunnittain.htm`

        Returned item fields by SSHY level:
        - Level 1 (`paikat.php`): `database`, `material`, `url`
        - Level 2 (`?type=...`): `parish`, `books`, `url`
        - Level 3 (`?plid=...`): `book`, `years`, `comment`, `detail`, `source` (prefer `AP`/`AP_I`/`AP_II`
          original scans over `MKO`/`UK`/`IK` microfilm), `archival_id`, `images`, `added`, `url`
        - Level 4 (`?bid=...`): `image`, `page` (handwritten book page `Sivu`, which often differs from
          the URL's `pnum` image index), `comment`, `url`

        `filter_text` matches whitespace-separated tokens (all must appear, case-insensitive)
        across EVERY column of a row plus its URL (e.g. `'rippikirja 1860'` or `'117 harja'`).
        Set `refresh=True` to bypass cache and fetch live HTML from SSHY.
        """
        target_url = page_url.strip() or MEMBER_ROOT_URL
        html = _decode_html(_cached_get_bytes(target_url, ".html", cache=cache, refresh=refresh))
        soup = BeautifulSoup(html, "html.parser")
        heading = _extract_heading(soup)
        _record_cache_title(cache, target_url, ".html", heading)

        if _is_viewer_page(target_url, soup):
            viewer_info = _parse_viewer_soup(target_url, soup)
            if viewer_info.get("citation"):
                _record_cache_title(cache, target_url, ".html", viewer_info["citation"])
            return {
                "page_url": target_url,
                "page_type": "viewer",
                "heading": heading,
                "headers": [],
                "total_matches": 0,
                "truncated": False,
                "items": [],
                "viewer": viewer_info,
            }

        table, table_cls = _find_data_table(soup)
        if table is not None:
            rows = table.find_all("tr")
            headers: list[str] = []
            data_rows: list[tuple[list[str], str, str]] = []

            for tr in rows:
                cell_tags = tr.find_all(["th", "td"], recursive=False)
                if not cell_tags:
                    continue
                cells = [_clean_text(c) for c in cell_tags]
                if not any(cells):
                    continue

                anchor = tr.find("a", href=True)
                if anchor is None:
                    if not headers and not data_rows:
                        headers = cells
                    continue

                href = str(anchor["href"])
                anchor_text = _clean_text(anchor)
                if not anchor_text:
                    img = anchor.find("img", alt=True)
                    anchor_text = str(img["alt"]).strip() if img else href
                full_url = _resolve_url(target_url, href)
                data_rows.append((cells, anchor_text, full_url))

            sample_href = data_rows[0][2] if data_rows else ""
            level = _detect_level(target_url, table_cls, headers, sample_href)

            matched: list[dict[str, Any]] = []
            for cells, anchor_text, full_url in data_rows:
                if not _matches_filter(filter_text, *cells, anchor_text, full_url):
                    continue
                matched.append(_row_to_item(level, headers, cells, anchor_text, full_url))

            total = len(matched)
            truncated = limit > 0 and total > limit
            items = matched[:limit] if limit > 0 else matched

            return {
                "page_url": target_url,
                "page_type": level,
                "heading": heading,
                "headers": headers,
                "total_matches": total,
                "truncated": truncated,
                "items": items,
            }

        fallback_items: list[dict[str, Any]] = []
        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            text = _clean_text(a)
            if not text:
                img = a.find("img", alt=True)
                text = str(img["alt"]).strip() if img else ""
            if not text:
                continue
            full_url = _resolve_url(target_url, href)
            if not _matches_filter(filter_text, text, full_url):
                continue
            fallback_items.append({"title": text, "url": full_url})

        total = len(fallback_items)
        truncated = limit > 0 and total > limit
        return {
            "page_url": target_url,
            "page_type": "generic",
            "heading": heading,
            "headers": [],
            "total_matches": total,
            "truncated": truncated,
            "items": fallback_items[:limit] if limit > 0 else fallback_items,
        }


    @mcp.tool()
    def search_parish_comments(
        parish_url: str,
        comment_query: str,
        book_filter: str = "",
        limit: int = 200,
        refresh: bool = False,
    ) -> CommentSearchResult:
        """
        Search volunteer-indexed page comments (`Kommentti` — village, farm, torp, or surname notes)
        across EVERY book in an SSHY parish (`paikat.php?plid=<id>`) in a single request.

        - `parish_url`: Level 3 parish URL, e.g. `https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php?plid=180`
          (or just a numeric `plid` such as `'180'`).
        - `comment_query`: Search string submitted to SSHY (`%` acts as a wildcard, e.g. `'Sorvari'`, `'Kuutti'`,
          or `'Harja%Sorvari'`).
        - `book_filter`: Optional local multi-token filter matched against the book heading/note and row
          (e.g. `'rippikirja 1860'` or `'AP'`) to narrow results to specific books or years.
        """
        cleaned_parish = parish_url.strip()
        if cleaned_parish.isdigit():
            cleaned_parish = f"{MEMBER_ROOT_URL}?plid={cleaned_parish}"

        cleaned_query = comment_query.strip()
        if not cleaned_query:
            raise ValueError("Provide a non-empty comment_query (e.g. 'Sorvari' or 'Kuutti').")

        form_data = {"qbook": cleaned_query, "xx": "Etsi"}
        raw = _cached_post_html(cleaned_parish, form_data, cache=cache, refresh=refresh)
        cache_id = f"POST:{cleaned_parish}?{urlencode(sorted(form_data.items()))}"

        html = _decode_html(raw)
        soup = BeautifulSoup(html, "html.parser")
        page_heading = _clean_text(soup.find("h2")) or _extract_heading(soup)
        _record_cache_title(cache, cache_id, ".html", f"{page_heading} [qbook={cleaned_query}]")

        current_book_heading = ""
        current_book_note = ""
        matches: list[CommentSearchMatch] = []

        for tbl in _leaf_tables(soup):
            classes = tbl.get("class") or []
            if "otsake" in classes:
                otsake_rows = [
                    _clean_text(tr)
                    for tr in tbl.find_all("tr")
                    if _clean_text(tr)
                ]
                current_book_heading = otsake_rows[0] if otsake_rows else ""
                current_book_note = " ".join(otsake_rows[1:]) if len(otsake_rows) > 1 else ""
                continue

            if "hakemisto" not in classes:
                continue

            for tr in tbl.find_all("tr"):
                anchor = tr.find("a", href=True)
                if anchor is None:
                    continue
                cells = [_clean_text(c) for c in tr.find_all(["th", "td"], recursive=False)]
                image = cells[0] if len(cells) > 0 else _clean_text(anchor)
                page = cells[1] if len(cells) > 1 else ""
                comment = cells[2] if len(cells) > 2 else ""
                full_url = _resolve_url(cleaned_parish, str(anchor["href"]))

                if not _matches_filter(
                    book_filter,
                    current_book_heading,
                    current_book_note,
                    image,
                    page,
                    comment,
                    full_url,
                ):
                    continue

                matches.append(
                    {
                        "book_heading": current_book_heading,
                        "book_note": current_book_note,
                        "image": image,
                        "page": page,
                        "comment": comment,
                        "url": full_url,
                    }
                )

        total = len(matches)
        truncated = limit > 0 and total > limit
        return {
            "parish_url": cleaned_parish,
            "comment_query": cleaned_query,
            "book_filter": book_filter,
            "total_matches": total,
            "truncated": truncated,
            "items": matches[:limit] if limit > 0 else matches,
        }


    @mcp.tool()
    def get_page_info(viewer_url: str, refresh: bool = False) -> ViewerInfo:
        """
        Fetch an SSHY Level 4 image viewer page (e.g. `paikat.php?bid=...&pnum=...`)
        and return its direct `image_url`, official SSHY `citation` ('Viite' — ideal for GEDCOM SOUR),
        `prev_url` / `next_url` page-flipping links, and parent `book_url` / `parish_url`.
        """
        html = _decode_html(_cached_get_bytes(viewer_url, ".html", cache=cache, refresh=refresh))
        soup = BeautifulSoup(html, "html.parser")
        info = _parse_viewer_soup(viewer_url, soup)
        _record_cache_title(cache, viewer_url, ".html", info.get("citation") or info.get("heading", ""))
        saved = analysis_store.summarize_saved_analyses(viewer_url)
        if saved:
            info["saved_analyses"] = saved
        return info


    @mcp.tool()
    def fetch_image(
        image_url: str,
        crop_left: float = 0.0,
        crop_top: float = 0.0,
        crop_right: float = 1.0,
        crop_bottom: float = 1.0,
        max_width: int = 2000,
        refresh: bool = False,
    ) -> Image:
        """
        Fetch an SSHY church record image (cached locally) and optionally crop it.
        Accepts either a direct image URL (`.jpg`) OR an SSHY viewer page URL
        (`paikat.php?bid=...&pnum=...`), automatically resolving the full-size image.

        Crop coordinates are normalized floats in `[0.0, 1.0]`.
        Always use a two-pass approach for 18th/19th-century handwriting:
        1. Full view `(0.0, 0.0, 1.0, 1.0)` to understand page layout and locate target row(s).
        2. Tight crop around the specific rows/columns at `max_width=2000` before transcribing
           names, dates, patronymics, or page cross-references.
        """
        if not (0.0 <= crop_left < crop_right <= 1.0 and 0.0 <= crop_top < crop_bottom <= 1.0):
            raise ValueError(
                "Crop coordinates must satisfy 0.0 <= crop_left < crop_right <= 1.0 "
                "and 0.0 <= crop_top < crop_bottom <= 1.0."
            )

        raw = fetch_image_bytes(image_url, cache=cache, refresh=refresh)
        with PILImage.open(io.BytesIO(raw)) as img:
            w, h = img.size
            box = (
                max(0, int(w * crop_left)),
                max(0, int(h * crop_top)),
                min(w, int(w * crop_right)),
                min(h, int(h * crop_bottom)),
            )
            cropped = img.crop(box)
            if cropped.width > max_width:
                ratio = max_width / cropped.width
                cropped = cropped.resize(
                    (max_width, int(cropped.height * ratio)),
                    PILImage.Resampling.LANCZOS,
                )

            out = io.BytesIO()
            cropped.convert("RGB").save(out, format="JPEG", quality=90)
            return Image(data=out.getvalue(), format="jpeg")
