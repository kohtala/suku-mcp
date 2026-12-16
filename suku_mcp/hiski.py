from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from bs4 import BeautifulSoup
from mcp.server.mcpserver import MCPServer

from . import cache_db

HISKI_CANONICAL_BASE_URL = "https://hiski.genealogia.fi/hiski"
HISKI_BASE_URL = os.environ.get("HISKI_BASE_URL", HISKI_CANONICAL_BASE_URL).rstrip("/")
HISKI_BACKUP_URLS: tuple[str, ...] = tuple(
    u.strip().rstrip("/")
    for u in os.environ.get("HISKI_BACKUP_URLS", "https://hiski.w1.fi/hiski").split(",")
    if u.strip()
)
SSHY_PARISH_URL_TEMPLATE = "https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php?plid={plid}"

HISKI_USER_AGENT = "suku-mcp/0.5 (personal research; HisKi index lookup)"
HISKI_MIN_REQUEST_INTERVAL_SEC = 1.5
HISKI_INDEX_TTL_SEC = float(os.environ.get("HISKI_TTL_HOURS", "168")) * 3600.0  # 7 days
HISKI_SEARCH_TTL_SEC = float(os.environ.get("HISKI_SEARCH_TTL_HOURS", "24")) * 3600.0  # 24 hours

VALID_BOOKS = ("kastetut", "vihityt", "haudatut", "muuttaneet", "kaikki")
ALLOWED_MAXKPL = (15, 30, 50, 100, 250, 500, 1000)

_last_hiski_request_ts: float = 0.0


class HisKiNeighbor(TypedDict):
    parish_id: str
    name: str
    sshy_parish_url: str


class HisKiCoverage(TypedDict):
    parish_id: str
    parish_name: str
    hiski_url: str
    sshy_parish_url: str
    coverage: dict[str, str]
    neighbors: list[HisKiNeighbor]


class HisKiSearchResult(TypedDict):
    parish_ids: list[str]
    book: str
    query_url: str
    sshy_parish_urls: list[str]
    total_returned: int
    summary: str
    items: list[dict[str, Any]]


def _hiski_rate_limit() -> None:
    global _last_hiski_request_ts
    elapsed = time.monotonic() - _last_hiski_request_ts
    if elapsed < HISKI_MIN_REQUEST_INTERVAL_SEC:
        time.sleep(HISKI_MIN_REQUEST_INTERVAL_SEC - elapsed)
    _last_hiski_request_ts = time.monotonic()


def _hiski_client() -> httpx.Client:
    """Create an HTTPX client for HisKi (never sends SSHY credentials)."""
    return httpx.Client(
        auth=None,
        headers={"User-Agent": HISKI_USER_AGENT},
        follow_redirects=True,
        timeout=30.0,
    )


def _hiski_candidate_bases(base_url: str = "") -> list[str]:
    """Return ordered, deduplicated HisKi base URLs (override/primary first, then backups)."""
    candidates: list[str] = []
    for raw in (base_url.strip().rstrip("/"), HISKI_BASE_URL, *HISKI_BACKUP_URLS):
        if raw and raw not in candidates:
            candidates.append(raw)
    return candidates


def _swap_hiski_base(url: str, target_base: str) -> str:
    """Replace the HisKi base prefix of a canonical URL with target_base."""
    for prefix in (HISKI_CANONICAL_BASE_URL, HISKI_BASE_URL, *HISKI_BACKUP_URLS):
        if prefix and url.startswith(prefix):
            return target_base + url[len(prefix):]
    return url


def _decode_hiski(raw: bytes) -> str:
    """Decode HisKi HTML (historically ISO-8859-1 / Windows-1252, occasionally UTF-8)."""
    try:
        text = raw.decode("utf-8")
        return text
    except UnicodeDecodeError:
        return raw.decode("windows-1252", errors="replace")


def _clean_cell_text(fragment: str) -> str:
    text = BeautifulSoup(fragment, "html.parser").get_text(" ", strip=True)
    text = text.replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _looks_like_hiski_outage(raw: bytes) -> bool:
    """Detect HTTP 200 maintenance/outage banners redirecting users to a backup mirror."""
    text = _decode_hiski(raw).lower()
    if "hiski.w1.fi" in text and "tapahtumaa löytyi" not in text and "tapahtumia löytyi" not in text:
        return True
    if "tietokanta" in text and ("virhe" in text or "häiriö" in text) and "<table" not in text:
        return True
    return False


def _cached_hiski_get(
    url: str,
    *,
    cache: cache_db.Cache,
    ttl_sec: float,
    refresh: bool = False,
    title: str = "",
    base_url: str = "",
) -> str:
    canonical_url = _swap_hiski_base(url, HISKI_CANONICAL_BASE_URL)
    key = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()
    filename = f"{key}.html"
    cache_path = cache.path_for(filename)

    if cache_path.exists() and not refresh:
        mtime = cache_path.stat().st_mtime
        if (time.time() - mtime) <= ttl_sec:
            cached_bytes = cache_path.read_bytes()
            if not _looks_like_hiski_outage(cached_bytes):
                cache.ensure_registered(filename, canonical_url, ".html", mtime, title=title)
                return _decode_hiski(cached_bytes)

    errors: list[str] = []
    data: bytes | None = None
    with _hiski_client() as client:
        for candidate_base in _hiski_candidate_bases(base_url):
            fetch_url = _swap_hiski_base(canonical_url, candidate_base)
            _hiski_rate_limit()
            try:
                resp = client.get(fetch_url)
                resp.raise_for_status()
                if _looks_like_hiski_outage(resp.content):
                    errors.append(f"{candidate_base}: outage/maintenance page")
                    continue
                data = resp.content
                break
            except httpx.HTTPError as exc:
                errors.append(f"{candidate_base}: {exc}")

    if data is None:
        raise RuntimeError(
            f"All HisKi endpoints failed for {canonical_url}: " + "; ".join(errors)
        )

    now = cache.write_atomic(filename, data)
    cache.record_entry(filename, canonical_url, ".html", now, title=title)
    return _decode_hiski(data)


def _format_srk_id(raw_id: int | str) -> str:
    num = int(str(raw_id).strip())
    return f"{num:04d}"


def _sshy_url_for_srk(srk_id: str) -> str:
    return SSHY_PARISH_URL_TEMPLATE.format(plid=int(srk_id))


def _load_parish_directory(
    *, cache: cache_db.Cache, refresh: bool = False, base_url: str = ""
) -> list[tuple[str, str]]:
    """Return list of (4-digit srk_id, parish_name) from HisKi's parish index."""
    html = _cached_hiski_get(
        f"{HISKI_CANONICAL_BASE_URL}?fi",
        cache=cache,
        ttl_sec=HISKI_INDEX_TTL_SEC,
        refresh=refresh,
        title="HisKi Seurakuntaluettelo",
        base_url=base_url,
    )
    parishes: list[tuple[str, str]] = []
    seen: set[str] = set()
    # HisKi omits closing </OPTION> tags, so parse <OPTION VALUE="NNNN">Name directly.
    for m in re.finditer(r'(?i)<option\b[^>]*value\s*=\s*["\']?(\d{3,4})["\']?[^>]*>([^<]+)', html):
        srk = _format_srk_id(m.group(1))
        name = re.sub(r"\s+", " ", m.group(2)).strip()
        if srk not in seen and name:
            seen.add(srk)
            parishes.append((srk, name))
    return parishes


def resolve_parish_ids(
    parish: str,
    *,
    cache: cache_db.Cache,
    refresh: bool = False,
    base_url: str = "",
) -> list[str]:
    """
    Resolve a parish specifier into one or more 4-digit HisKi srk IDs.
    Accepts:
    - Numeric ID(s): '180', '0180', '0180,0124,0553'
    - SSHY parish URL: 'https://.../paikat.php?plid=180'
    - HisKi parish URL: 'https://hiski.genealogia.fi/hiski?fi+0180'
    - Parish name(s) in Finnish or Swedish: 'Kauhajoki', 'Östermark', 'Teuva, Isojoki'
    """
    cleaned = parish.strip()
    if not cleaned:
        raise ValueError("Provide a parish name, numeric ID (e.g. '0180'), or SSHY/HisKi URL.")

    if "plid=" in cleaned:
        qs = parse_qs(urlparse(cleaned).query)
        if "plid" in qs and qs["plid"][0].isdigit():
            return [_format_srk_id(qs["plid"][0])]

    m_hiski = re.search(r"/hiski\?(?:fi|se|en)\+([0-9,]+)", cleaned)
    if m_hiski:
        return [_format_srk_id(part) for part in m_hiski.group(1).split(",") if part.isdigit()]

    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if parts and all(p.isdigit() for p in parts):
        return [_format_srk_id(p) for p in parts]

    directory = _load_parish_directory(cache=cache, refresh=refresh, base_url=base_url)
    resolved: list[str] = []
    for part in parts:
        if part.isdigit():
            resolved.append(_format_srk_id(part))
            continue
        needle = part.lower()
        exact = [
            srk
            for srk, name in directory
            if name.lower() == needle
            or any(seg.strip().lower() == needle for seg in name.split("-"))
        ]
        if exact:
            resolved.append(exact[0])
            continue
        substr = [srk for srk, name in directory if needle in name.lower()]
        if len(substr) == 1:
            resolved.append(substr[0])
            continue
        if len(substr) > 1:
            choices = [f"{srk} ({name})" for srk, name in directory if srk in substr][:8]
            raise ValueError(
                f"Ambiguous parish name {part!r}; matches: {', '.join(choices)}. "
                "Pass a more specific name or numeric ID."
            )
        raise ValueError(f"Parish {part!r} not found in HisKi parish directory.")
    return resolved


def get_coverage(
    parish: str,
    *,
    cache: cache_db.Cache,
    refresh: bool = False,
    base_url: str = "",
) -> HisKiCoverage:
    """Return HisKi indexed year coverage and neighbouring parishes for a parish."""
    ids = resolve_parish_ids(parish, cache=cache, refresh=refresh, base_url=base_url)
    srk = ids[0]

    # 1. Parish overview page has neighbouring parishes.
    overview_url = f"{HISKI_CANONICAL_BASE_URL}?fi+{srk}"
    overview_html = _cached_hiski_get(
        overview_url,
        cache=cache,
        ttl_sec=HISKI_INDEX_TTL_SEC,
        refresh=refresh,
        title=f"HisKi parish {srk}",
        base_url=base_url,
    )
    ov_soup = BeautifulSoup(overview_html, "html.parser")

    # Determine canonical parish name from directory or page heading.
    parish_name = srk
    for dir_srk, dir_name in _load_parish_directory(cache=cache, base_url=base_url):
        if dir_srk == srk:
            parish_name = dir_name
            break

    neighbors: list[HisKiNeighbor] = []
    seen_neighbors: set[str] = {srk}
    for a in ov_soup.find_all("a", href=True):
        href = str(a["href"])
        m = re.match(r"^/hiski\?fi\+(\d{3,4})$", href)
        if not m:
            continue
        n_id = _format_srk_id(m.group(1))
        if n_id in seen_neighbors:
            continue
        seen_neighbors.add(n_id)
        n_name = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        neighbors.append(
            {
                "parish_id": n_id,
                "name": n_name,
                "sshy_parish_url": _sshy_url_for_srk(n_id),
            }
        )

    # 2. Statistics page lists exact indexed year ranges per book type.
    stats_url = f"{HISKI_CANONICAL_BASE_URL}?fi+{srk}+tilastot"
    stats_html = _cached_hiski_get(
        stats_url,
        cache=cache,
        ttl_sec=HISKI_INDEX_TTL_SEC,
        refresh=refresh,
        title=f"HisKi {parish_name} ({srk}) tilastot",
        base_url=base_url,
    )
    stats_text = BeautifulSoup(stats_html, "html.parser").get_text("\n", strip=True)
    coverage: dict[str, str] = {}
    lines = [ln.strip() for ln in stats_text.splitlines() if ln.strip()]
    label_map = {
        "kastetut": "kastetut",
        "vihityt": "vihityt",
        "haudatut": "haudatut",
        "muuttaneet": "muuttaneet",
        "kaikki": "kaikki",
    }
    for idx, ln in enumerate(lines):
        key = label_map.get(ln.lower())
        if key and idx + 1 < len(lines) and lines[idx + 1].startswith("("):
            coverage[key] = lines[idx + 1].strip("() ")

    return {
        "parish_id": srk,
        "parish_name": parish_name,
        "hiski_url": overview_url,
        "sshy_parish_url": _sshy_url_for_srk(srk),
        "coverage": coverage,
        "neighbors": neighbors,
    }


def _nearest_maxkpl(limit: int) -> int:
    for val in ALLOWED_MAXKPL:
        if limit <= val:
            return val
    return ALLOWED_MAXKPL[-1]


def _parse_hiski_result_tables(html: str) -> tuple[list[dict[str, Any]], str]:
    """
    Lenient parser for HisKi search results whose HTML omits </TR>, </TH>, and </TD>.
    Handles single-parish, multi-parish, and 'kaikki' multi-table responses.
    """
    items: list[dict[str, Any]] = []

    # Split into sections headed by <FONT SIZE="+2"><B>Parish - book</B></FONT>
    section_pattern = re.compile(
        r'(?is)<font\s+size=["\']?\+2["\']?\s*>\s*<b>(.*?)</b>\s*</font>'
    )
    matches = list(section_pattern.finditer(html))

    sections: list[tuple[str, str]] = []
    if matches:
        for i, m in enumerate(matches):
            title = _clean_cell_text(m.group(1))
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(html)
            sections.append((title, html[start:end]))
    else:
        sections.append(("", html))

    table_pattern = re.compile(r"(?is)<table\b[^>]*border\s*=\s*[\"']?1[\"']?[^>]*>(.*?)</table\s*>")

    for section_title, section_html in sections:
        for tm in table_pattern.finditer(section_html):
            table_body = tm.group(1)
            raw_rows = re.split(r"(?i)<tr\b[^>]*>", table_body)
            headers: list[str] = []

            for raw_row in raw_rows:
                if not raw_row.strip():
                    continue
                if re.search(r"(?i)<th\b", raw_row):
                    raw_ths = re.split(r"(?i)<th\b[^>]*>", raw_row)[1:]
                    headers = [_clean_cell_text(h) for h in raw_ths]
                    continue

                if not re.search(r"(?i)<td\b", raw_row):
                    continue

                raw_tds = re.split(r"(?i)<td\b[^>]*>", raw_row)[1:]
                if not raw_tds:
                    continue

                permalink = ""
                srk_from_link = ""
                for td_html in raw_tds:
                    m_href = re.search(r'(?i)href\s*=\s*["\'](/hiski\?[^"\']+)["\']', td_html)
                    if m_href:
                        permalink = f"https://hiski.genealogia.fi{m_href.group(1)}"
                        m_srk = re.search(r"\?(?:fi|se|en)\+(\d{3,4})\+", m_href.group(1))
                        if m_srk:
                            srk_from_link = _format_srk_id(m_srk.group(1))
                        break

                cells = [_clean_cell_text(td_html) for td_html in raw_tds]
                if not any(cells):
                    continue

                row_obj: dict[str, Any] = {}
                if section_title:
                    row_obj["section"] = section_title
                if permalink:
                    row_obj["url"] = permalink
                if srk_from_link:
                    row_obj["sshy_parish_url"] = _sshy_url_for_srk(srk_from_link)

                if headers and len(headers) == len(cells):
                    for h_name, val in zip(headers, cells):
                        if val:
                            row_obj[h_name] = val
                else:
                    row_obj["cells"] = cells

                items.append(row_obj)

    # Extract summary lines (e.g. "2 tapahtumaa löytyi.", "Tapahtumia löytyi noin ...")
    plain = BeautifulSoup(html, "html.parser").get_text("\n", strip=True)
    summary_lines = [
        ln.strip()
        for ln in plain.splitlines()
        if any(
            kw in ln.lower()
            for kw in ("tapahtumaa löytyi", "tapahtumia löytyi", "ei löytynyt", "yhteensä")
        )
    ]
    summary = " | ".join(dict.fromkeys(summary_lines))
    return items, summary


def search(
    parish: str,
    *,
    cache: cache_db.Cache,
    book: str = "kastetut",
    include_neighbors: bool = False,
    year_from: str = "",
    year_to: str = "",
    first_name: str = "",
    person1_first: str = "",
    person1_patronymic: str = "",
    person1_surname: str = "",
    person1_occupation: str = "",
    person2_first: str = "",
    person2_patronymic: str = "",
    person2_surname: str = "",
    person2_occupation: str = "",
    village: str = "",
    free_text: str = "",
    max_results: int = 100,
    refresh: bool = False,
    base_url: str = "",
) -> HisKiSearchResult:
    """Query HisKi transcribed historical records and return structured rows."""
    book_clean = book.strip().lower()
    if book_clean not in VALID_BOOKS:
        raise ValueError(f"Invalid book {book!r}. Must be one of: {', '.join(VALID_BOOKS)}.")

    srk_ids = resolve_parish_ids(parish, cache=cache, refresh=refresh, base_url=base_url)
    if include_neighbors and len(srk_ids) == 1:
        cov = get_coverage(srk_ids[0], cache=cache, refresh=refresh, base_url=base_url)
        for nb in cov["neighbors"]:
            if nb["parish_id"] not in srk_ids:
                srk_ids.append(nb["parish_id"])

    params: dict[str, str] = {
        "komento": "haku",
        "srk": ",".join(srk_ids),
        "kirja": book_clean,
        "kieli": "fi",
        "maxkpl": str(_nearest_maxkpl(max_results)),
    }

    if year_from.strip():
        params["alkuvuosi"] = year_from.strip()
    if year_to.strip():
        params["loppuvuosi"] = year_to.strip()
    if village.strip():
        params["ikyla"] = village.strip()

    if first_name.strip():
        if book_clean == "kastetut":
            params["etunimi"] = first_name.strip()
        elif not person1_first.strip():
            params["ietunimi"] = first_name.strip()

    field_map = {
        "ietunimi": person1_first,
        "ipatronyymi": person1_patronymic,
        "isukunimi": person1_surname,
        "iammatti": person1_occupation,
        "aetunimi": person2_first,
        "apatronyymi": person2_patronymic,
        "asukunimi": person2_surname,
        "aammatti": person2_occupation,
        "vapaaAND": free_text,
    }
    for param_name, val in field_map.items():
        if val.strip():
            params[param_name] = val.strip()

    query_url = f"{HISKI_CANONICAL_BASE_URL}?{urlencode(params, encoding='iso-8859-1', errors='replace')}"
    html = _cached_hiski_get(
        query_url,
        cache=cache,
        ttl_sec=HISKI_SEARCH_TTL_SEC,
        refresh=refresh,
        title=f"HisKi {book_clean} srk={params['srk']} {year_from}-{year_to}".strip(),
        base_url=base_url,
    )

    items, summary = _parse_hiski_result_tables(html)
    if max_results > 0 and len(items) > max_results:
        items = items[:max_results]

    return {
        "parish_ids": srk_ids,
        "book": book_clean,
        "query_url": query_url,
        "sshy_parish_urls": [_sshy_url_for_srk(s) for s in srk_ids],
        "total_returned": len(items),
        "summary": summary,
        "items": items,
    }


def register_tools(mcp: MCPServer, *, cache: cache_db.Cache) -> None:
    """Register HisKi MCP tools on the given MCPServer."""

    @mcp.tool()
    def hiski_coverage(
        parish: str,
        refresh: bool = False,
        base_url: str = "",
    ) -> HisKiCoverage:
        """
        Check which years HisKi (SSS's transcribed Finnish historical church-book index) covers for a
        parish, and return its neighbouring parishes plus matching SSHY `plid` URLs.

        Always check coverage before concluding that 0 `hiski_search` hits means a record does not exist
        (many parishes stop around 1850–1890 in HisKi).

        - `parish`: Parish name in Finnish or Swedish (e.g. `'Kauhajoki'`, `'Östermark'`, `'Storå'`),
          numeric ID (`'180'` / `'0180'`), or SSHY/HisKi parish URL (`?plid=180`).
        - `base_url`: Optional HisKi mirror URL (e.g. `'https://hiski.w1.fi/hiski'`); automatically
          falls back to `HISKI_BACKUP_URLS` (`https://hiski.w1.fi/hiski`) if primary fails.
        """
        return get_coverage(
            parish,
            cache=cache,
            refresh=refresh,
            base_url=base_url,
        )


    @mcp.tool()
    def hiski_search(
        parish: str,
        book: str = "kastetut",
        include_neighbors: bool = False,
        year_from: str = "",
        year_to: str = "",
        first_name: str = "",
        person1_first: str = "",
        person1_patronymic: str = "",
        person1_surname: str = "",
        person1_occupation: str = "",
        person2_first: str = "",
        person2_patronymic: str = "",
        person2_surname: str = "",
        person2_occupation: str = "",
        village: str = "",
        free_text: str = "",
        max_results: int = 100,
        refresh: bool = False,
        base_url: str = "",
    ) -> HisKiSearchResult:
        """
        Search HisKi (hiski.genealogia.fi) transcribed Finnish baptisms, marriages, burials, or moves
        and return structured rows with HisKi permalinks and matching SSHY parish URLs.

        - `parish`: Parish name(s), numeric ID(s) (`'180'`, `'0180,0124,0553'`), or SSHY/HisKi URL.
        - `book`: `'kastetut'` (baptisms), `'vihityt'` (marriages), `'haudatut'` (burials),
          `'muuttaneet'` (moves), or `'kaikki'` (all).
        - `include_neighbors`: When `True` with a single parish, automatically searches all neighbouring
          parishes listed by HisKi.
        - `first_name`: Child's given name in `'kastetut'` (falls back to `person1_first` in other books).
        - `person1_*` (`ietunimi`/`ipatronyymi`/`isukunimi`/`iammatti`):
          Father in `'kastetut'`, groom in `'vihityt'`, deceased in `'haudatut'`, person in `'kaikki'`.
          Note: for a child with patronymic *Andersson*, put `'Anders'` in `person1_first`, NOT `person1_patronymic`.
        - `person2_*` (`aetunimi`/`apatronyymi`/`asukunimi`/`aammatti`):
          Mother in `'kastetut'`, bride in `'vihityt'`, relative in `'haudatut'`.
        - `village` (`ikyla`): Village/farm name (`%` works as a wildcard across text fields).
        - `free_text` (`vapaaAND`): Free-text filter (primarily for `book='kaikki'`).
        - `base_url`: Optional HisKi mirror URL (e.g. `'https://hiski.w1.fi/hiski'`); automatically
          falls back to `HISKI_BACKUP_URLS` (`https://hiski.w1.fi/hiski`) if primary fails.
        """
        return search(
            parish,
            cache=cache,
            book=book,
            include_neighbors=include_neighbors,
            year_from=year_from,
            year_to=year_to,
            first_name=first_name,
            person1_first=person1_first,
            person1_patronymic=person1_patronymic,
            person1_surname=person1_surname,
            person1_occupation=person1_occupation,
            person2_first=person2_first,
            person2_patronymic=person2_patronymic,
            person2_surname=person2_surname,
            person2_occupation=person2_occupation,
            village=village,
            free_text=free_text,
            max_results=max_results,
            refresh=refresh,
            base_url=base_url,
        )
