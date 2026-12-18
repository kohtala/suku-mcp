from __future__ import annotations

from urllib.parse import urlparse

from mcp.server.mcpserver import MCPServer

from . import analysis_store, astia, cache_db, hiski, htr, riksarkivet, sshy
from .sshy import (
    MEMBER_CHURCH_ARCHIVES_URL,
    MEMBER_RECENT_ADDITIONS_URL,
    MEMBER_ROOT_URL,
    PUBLIC_CHURCH_ARCHIVES_URL,
)

SERVER_INSTRUCTIONS = f"""\
Finnish genealogy MCP server (SSHY, HisKi, Astia/SAY) for navigating and reading digitized Finnish historical & church records.

## 0. Fast Index First: HisKi (Transcribed Births, Marriages, Burials, Moves)
Before paging through scanned birth/marriage/burial books on SSHY, check **HisKi** (SSS's free
transcribed index — parish IDs match SSHY's `plid`, e.g. Kauhajoki `0180` ↔ `plid=180`):
1. Call `hiski_coverage(parish)` first to see which years HisKi actually indexes for that parish
   (e.g. Kauhajoki ends at 1850 — 0 results after the cutoff means *not indexed*, not *doesn't exist*)
   and to discover neighbouring parishes.
2. Call `hiski_search(parish, book="kastetut"|"vihityt"|"haudatut"|"muuttaneet"|"kaikki", ...)`
   (set `include_neighbors=True` to search neighbouring parishes simultaneously).
   - **Important parameter tip for `kastetut` (baptisms):** `first_name` is the child's name,
     `person1_first` (`ietunimi`) is the **father's given name** (so for "Johan Andersson",
     set `first_name="Johan"` and `person1_first="Anders"` — NOT `person1_patronymic`, which is
     the father's own patronymic!). `%` works as a wildcard.
3. Always **verify** HisKi leads against the original SSHY scan (`fetch_image` + zoom crop) and
   record both sources.

## 1. Starting URLs (Entry Points)
- **All member databases (Level 1 — default when `page_url` is omitted in `list_links`):**
  `{MEMBER_ROOT_URL}`
- **Direct Level 2 database shortcuts (skip Level 1):**
  - Finnish church archives (*Kirkonarkistot* — most genealogy queries start here):
    `{MEMBER_CHURCH_ARCHIVES_URL}`
  - Ingrian church archives (*Kirkonarkistot Inkeri*): `{MEMBER_ROOT_URL}?type=2`
  - Foreign Finnish congregations (*Kirkonarkistot Ulkomaat*): `{MEMBER_ROOT_URL}?type=6`
  - Poll-tax / census registers (*Läänin- ja voudintilit / henkikirjat*): `{MEMBER_ROOT_URL}?type=3`
  - Court records (*Tuomioistuimet / tuomiokirjat*): `{MEMBER_ROOT_URL}?type=4`
  - Military / regiment records (*Rykmentit / sotilasasiakirjat*): `{MEMBER_ROOT_URL}?type=5`
  - Newly added scans (last 30 days): `{MEMBER_RECENT_ADDITIONS_URL}`
- **Public unauthenticated fallback** (older B&W microfilm scans only; use only if member URLs return 401):
  `{PUBLIC_CHURCH_ARCHIVES_URL}`

## 2. SSHY 4-Level Navigation Workflow
1. **Find the parish (Level 2, `?type=1` -> `?plid=<id>`):**
   Call `list_links("{MEMBER_CHURCH_ARCHIVES_URL}", filter_text="<parish>")`.
   Parishes often carry bilingual Finnish/Swedish names (e.g. `Teuva - Östermark`, `Isojoki - Storå`,
   `Ähtäri - Etseri`); filtering by either name works.
2. **Choose the right book (Level 3, `?plid=<id>` -> `?bid=<id>`):**
   Call `list_links(parish_url, filter_text="rippikirja 1860")` (space-separated tokens match across ALL columns).
   - **Common book types (`book`):**
     - `rippikirja`: Communion book (*husförhörslängd*) — households organized by village & farm, with birth dates, moves, and cross-references.
     - `lastenkirja`: Pre-confirmation children's book — check whenever children are not listed inline in `rippikirja`.
     - `syntyneet`, `vihityt`, `kuolleet` (or combined `syntyneet-vihityt-kuolleet`): Births/baptisms, marriages, deaths/burials.
     - `muuttaneet` (`sisäänmuuttaneet` / `ulosmuuttaneet`) & `muuttokirjoja`: Parish move-in/out registers and moving certificates.
     - `rippilapset`: Confirmation lists.
   - **Prefer `AP` sources (`source` / `Lähde`):**
     - **`AP` / `AP_I` / `AP_II` (*Alkuperäinen*)** are modern high-resolution scans of the original archive volumes (with archival signum `archival_id`, e.g. `I Aa:12`). **Always prefer `AP` over `MKO` / `UK` / `IK` / `TK`** (older microfiche/microfilm scans) for legibility.
     - Exception: sometimes volunteer page comments (`Kommentti`) were entered on an older `MKO`/`UK` copy before `AP` was uploaded — `search_parish_comments` searches all copies, and book page numbers (`Sivu`) match between copies of the same original volume.
3. **Locate the target page (Level 4, `?bid=<id>` -> `?bid=<id>&pnum=<n>`):**
   - **Fast cross-book village/farm search:** Call `search_parish_comments(parish_url, "Sorvari", book_filter="rippikirja 1860")` to search volunteer page comments across *every* book in the parish at once (`%` works as a wildcard).
   - **Within one book:** Call `list_links(book_url, filter_text="<village/farm or page>")`.
   - **`pnum` vs `page` (`Sivu`):** `pnum` in the URL (`&pnum=40` / `40.jpg`) is the **digital image index**, NOT the original handwritten book page number (`page` / `Sivu`, e.g. `37`). Unindexed pages have blank `page`/`comment`; estimate `pnum` from neighboring indexed rows or step through pages via `prev_url` / `next_url` from `get_page_info`.
4. **Read handwriting (`fetch_image`) & record citations (`get_page_info`):**
   - Pass the Level 4 viewer URL (`paikat.php?bid=...&pnum=...`) directly to `fetch_image`.
   - **Mandatory two-pass zoom for 18th/19th-century handwriting:**
     1. Fetch full page `(0.0, 0.0, 1.0, 1.0)` first to inspect page layout and find the target row(s).
     2. Fetch tight crops (e.g. left side `crop_left=0.0, crop_right=0.55` for names/birthdates, right side `crop_left=0.48, crop_right=1.0` for moves/notes, with narrow `crop_top`..`crop_bottom` around the family) at `max_width=2000` before transcribing Kurrent/Swedish script, dates, or page references (such as `p. 117`, `fr. Storå 1841`, `till p. 114 -56`).
   - Call `get_page_info(viewer_url)` for the official SSHY `citation` (`Viite`), direct `image_url`, and `prev_url` / `next_url`.

## 3. Git-Tracked Page & Image Analysis Store (`analyses/`)
Expensive AI image readings (transcriptions, translations, photo/map analyses) are stored as
per-page JSON files in the repository (`analyses/sshy/bid_<bid>/pnum_<pnum>.json` and
`analyses/images/<slug>_<hash>.json`) so they are tracked in Git and reused across sessions
without re-reading images. (Local SQLite `cache.db` is strictly for ephemeral SSHY/HisKi HTTP cache.)
- **Check before `fetch_image`:** Call `get_page_analysis(viewer_url)` or `search_analyses(query)`
  first (and inspect `saved_analyses` returned by `get_page_info`). If the target household or
  full page is already transcribed, reuse it instead of fetching the image again.
- **Save after reading:** After transcribing a page/crop or completing any other image analysis,
  call `save_page_analysis(...)` with verbatim `content`, `coverage` (`"partial"` for a crop/household
  or `"full"` for an entire page), `crop_box`, `subjects`, `person_refs` (JSON list of
  `{{"gedcom", "xref", "name", "role", "box"}}`), `page_links` (JSON list of
  `{{"direction": "from"|"to"|"related", "label", "target_source_id", "for_xref"}}`), and citation metadata.
- **Person navigation:** Call `get_person_pages(xref="@I1@", gedcom="...")` to retrieve all
  analyzed pages, overlay coordinates, and cross-page links for any person across GEDCOM files.

## 4. National Archives of Finland (Astia & Digihakemisto — SAY, Henkikirjat, Tuomiokirjat)
For 1500s-1700s records not in SSHY (such as *Suomen asutuksen yleisluettelo* / SAY, poll-tax
registers, and court records), use the Digihakemisto/Astia tools (no authentication required):
- `astia_search(query)` — search collections or use shortcuts (`'say'`, `'henkikirjat'`, `'voudintilit'`, `'tuomiokirjat'`).
- `astia_list(url_or_id, filter_text=...)` — browse sub-collections or digitized pages (with volunteer village/farm descriptions).
- `astia_fetch_image(url_or_ref, crop_left=..., ...)` — fetch & zoom-crop full-resolution Astia JPEGs.
- Save Astia transcriptions with `save_page_analysis` using `astia_viewer_url` (stored under `analyses/astia/`).

## 5. Swedish National Archives (Riksarkivet — IIIF Scans)
Use `ra-mcp` to search NAD finding aids and HTR text, then verify every reading on the original scan:
- `riksarkivet_fetch_image(url_or_ref, crop_left=..., ...)` — fetch & zoom-crop full-resolution Riksarkivet IIIF JPEGs (accepts `sok.riksarkivet.se/bildvisning/<id>`, `lbiiif.riksarkivet.se/...`, `riksarkivet:<id>`, or bare bildvisning ID).
- `transcribe_crop(...)` also supports Riksarkivet URLs/IDs for Pass 2 single-line HTR.
- Save verified transcriptions with `save_page_analysis` using the `sok.riksarkivet.se/bildvisning/<id>` URL as `source_id` (stored under `analyses/riksarkivet/`).

## 6. Optional Single-Line HTR (`transcribe_crop`)
When the optional `htr` extra (`torch`, `transformers`) is installed, **prefer `transcribe_crop(image_url, crop_left, crop_top, crop_right, crop_bottom)` for Pass 2 line reading** on difficult 17th-19th century Kurrent/Swedish handwriting (marriages, burials, court records, and individual name lines) to save vision tokens:
1. First inspect the full page once with `fetch_image` / `astia_fetch_image` to locate the target entry and line coordinates.
2. Run `transcribe_crop` on tight **single-line** crops for the relevant lines.
3. Fall back to high-res visual zoom (`fetch_image` / `astia_fetch_image`) when `transcribe_crop` is uncertain/garbled, or when column alignment matters (communion-date grids, ditto marks, tax fractions).
"""

mcp = MCPServer("suku-mcp", instructions=SERVER_INSTRUCTIONS)
cache = cache_db.Cache(cache_db.CACHE_DIR, cache_db.DB_PATH)


def _fetch_any_image_bytes(image_url: str, refresh: bool = False) -> bytes:
    stripped = image_url.strip()
    host = (urlparse(stripped).hostname or "").lower()
    if stripped.startswith(("astia:", "id:")) or host.endswith(
        ("astia.narc.fi", "digihakemisto.net")
    ):
        return astia.fetch_image_bytes(stripped, cache=cache, refresh=refresh)
    if (
        stripped.lower().startswith(("riksarkivet:", "arkis!"))
        or host in riksarkivet.RIKSARKIVET_ALLOWED_HOSTS
        or riksarkivet.parse_bild_id(stripped) is not None
    ):
        return riksarkivet.fetch_image_bytes(stripped, cache=cache, refresh=refresh)
    return sshy.fetch_image_bytes(stripped, cache=cache, refresh=refresh)


sshy.register_tools(mcp, cache=cache)
hiski.register_tools(mcp, cache=cache)
astia.register_tools(mcp, cache=cache)
riksarkivet.register_tools(mcp, cache=cache)
htr.register_tools(mcp, fetch_image_bytes=_fetch_any_image_bytes)
cache_db.register_tools(mcp, cache=cache)
analysis_store.register_tools(
    mcp,
    viewer_metadata=lambda source_id: sshy.cached_viewer_metadata(source_id, cache=cache),
)


def main() -> None:
    with cache:
        mcp.run()


if __name__ == "__main__":
    main()
