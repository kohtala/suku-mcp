---
name: genealogy-research
description: >-
  Use when doing Finnish or Swedish genealogy research (SSHY, HisKi,
  Astia/SAY, Riksarkivet), transcribing archival scans, saving page
  analyses, updating GEDCOM files, or maintaining RESEARCH.md and
  descendant stories.
---

# SSHY, HisKi & Astia Genealogy Research Rules

## Session Kickoff
- Read `RESEARCH.md` at the start of a research session to pick up branch status, known discrepancies, working leads, and immediate next steps.
- **Keep `RESEARCH.md` lean (no GEDCOM duplication) & log checked sources:** Treat GEDCOM files as the single source of truth for verified people, dates, residences, and full citations; keep `RESEARCH.md` as a lightweight handoff, TODO log, and **Checked Sources Log (Including Negative Results)** recording which archives, books, and search queries were checked and whether they produced hits, 0 hits, or coverage gaps so they are not re-searched.

## Research & Verification Workflow
- **Index first, always verify on the original scan:** Check `hiski_coverage` and `hiski_search` for baptisms, marriages, burials, and moves before paging through scanned registers. Never treat 0 HisKi hits outside a parish's indexed year range as proof that a record does not exist.
- **Prefer original scans (`AP`):** When locating a book on SSHY, prefer `AP` / `AP_I` / `AP_II` original archive scans over older `MKO` / `UK` / `IK` microfilm copies.
- **Check saved analyses before fetching images:** Before calling `fetch_image` on an SSHY page or re-analyzing any image, check `get_page_analysis` or `search_analyses` (and `get_page_info`'s `saved_analyses`) to reuse existing transcriptions/analyses from the Git-tracked `analyses/` directory.
- **Save linked analyses in Git (cache stays ephemeral):** Keep local SQLite (`cache.db`) strictly for rebuildable SSHY/HisKi/Astia/Riksarkivet HTTP caching. After transcribing an SSHY, Astia, or Riksarkivet page/crop (using the viewer URL as `source_id`), call `save_page_analysis` with verbatim `content`, `coverage` (`partial` vs `full`), `crop_box`, `subjects`, `person_refs` (`gedcom`, `xref`, `name`, `role`, optional row `box`), and `page_links` (`from`/`to`/`related`, `label`, `target_source_id`, `for_xref`) so the shared `analyses/` JSON store (`analyses/sshy/`, `analyses/astia/`, `analyses/riksarkivet/`) stays linkable across multiple GEDCOM files and future book-overlay UIs.
- **Verify date order and index truncations on `AP` scans:** Check whether 18th-century communion books use `M/D` or `D/M` format against known baptisms on the same page, and verify burial dates/ages on the original scan (HisKi occasionally truncates ages or lists burial dates under death).
- **Two-pass zoom before transcribing:** Call `fetch_image` / `astia_fetch_image` / `riksarkivet_fetch_image` on the full page first to locate the household or entry. For Pass 2, prefer `transcribe_crop` on tight single-line crops (`crop_left`, `crop_top`, `crop_right`, `crop_bottom`) for difficult 17th–19th century Kurrent/Swedish handwriting (marriages, burials, court records, and name lines) when available, and use high-res visual zoom crops when column alignment matters (communion-date grids, ditto marks, tax fractions) or when HTR is uncertain.
- **Check parish history and neighbours:** When a line ends or a person arrives from elsewhere, check neighbouring parishes (returned by `hiski_coverage`) and historical mother parishes/chapelries (for example, Kauhajoki was a chapel of Ilmajoki until 1858/1892).

## Evidence, Citations & GEDCOM
- **Preserve discrepancies:** Never silently overwrite conflicting birth dates, names, or spellings across books; record all variants and their sources in `NOTE`.
- **Persist all verified discoveries:** Record every verified family member (including second spouses, half-siblings, infant deaths, and residences) found on scans into the GEDCOM and `analyses/`, not only in chat or narrative stories.
- **Complete citations with transcribed text:** Every `SOUR` citation must include:
  - Book title, years, and archival signum (`A:tunnus` / `archival_id`),
  - Page number (`PAGE`) and direct SSHY/HisKi URL (`WWW`, using `get_page_info`'s `citation`), and
  - The relevant text as it reads on the cited page (verbatim transcription of the entry, e.g. in GEDCOM `DATA`/`TEXT`), noting any uncertain readings.
- **User confirmation before GEDCOM edits:** Present transcribed findings and source citations for user confirmation before appending new generations to the target GEDCOM file (GEDCOM 5.5.1, UTF-8, compatible with `webtrees`).
- **GEDCOM organization & candidate `FAMC` links:** Keep unrelated research trees in separate GEDCOM files. To aid `webtrees` navigation, a person may carry multiple `1 FAMC @F...@` links (placing either the confirmed/placeholder `FAMC` or the strongest candidate `FAMC` first for `webtrees` pedigree visibility). Whenever a person has multiple `1 FAMC` links, attach a `2 NOTE` to **each** `FAMC` indicating its status and candidate strength (e.g., `PAIKKAMERKKI ...` or `EHDOKASPERHE (vahva/kohtalainen/heikko ehdokas, ei vielä todistettu): ...` with key caveats). If separate cousin GEDCOMs are kept, cut them at the connecting MRCA link stub (`VAIN LINKKITYNKÄ`) without duplicating ancestors.
- **Sync `analyses/` links on GEDCOM moves:** Whenever moving, consolidating, or renumbering individuals across GEDCOM files, immediately audit and update `person_refs` in all `analyses/**/*.json` files and verify 0 missing or mismatched xrefs.
- **GEDCOM language:** Write Finnish-research GEDCOMs in Finnish (`1 LANG Finnish`, `..., Suomi`, Finnish `NOTE`s) unless the tree is meant for English-speaking descendants, always keeping verbatim archival `DATA`/`TEXT` quotes intact.
- **Shareable descendant stories:** Save narrative life stories under `stories/` in plain, readable prose without raw SSHY URLs or verbatim archival citations unless requested.
