---
name: astia-tuomiokirjat
description: >-
  Use when searching Finnish National Archives (Kansallisarkisto / Astia)
  records: SAY (Suomen asutuksen yleisluettelo), 1600s-1700s henkikirjat
  (läänintilit), or HTR full-text tuomiokirjat via the Kansallisarkisto MCP.
---

# Astia, SAY & Tuomiokirjat Research Workflow

## 1. SAY (Suomen asutuksen yleisluettelo, `1585519449`)
- Call `astia_list("say", filter_text="<stem>")` using **Finnish genitive stems**
  (e.g. `"Ruove"`, `"Kälvi"`, `"Ilmajo"` — nominative `"Ruovesi"` returns 0 because
  collection titles use genitive: *Ruoveden*, *Kälviän*).
- Drill into the parish collection → period volume → page list filtered by farm/village
  name, then use two-pass `astia_fetch_image` (full page, then tight crop at `max_width=2000`).

## 2. 1600s–1700s Pohjanmaa *Henkikirjat* (`1590470773`)
- When SAY lacks 1600s coverage (e.g. Lapua/Töysä before 1720) or omits details,
  browse `Pohjanmaan läänin tilejä — Asiakirjat` (`1590470773`) filtered by year
  → open that year's **`Tositekirja`** → filter pages by parish/village (`"Töys"`,
  `"Ilmol"`, `"Lappo"`) and look for **`MANTAALIT`** / **`Qwarntulls Mantals Längd`**.
- Note: 1706–1708 Ilmajoki *henkikirjat* omit host patronymics and host wives' given
  names (`och hust.`), so use *tuomiokirjat* when those are needed.
- **Pass 2 reading:** After locating the target farm on the full-page `astia_fetch_image`
  scan, prefer `transcribe_crop` on tight single-line crops for difficult 1600s–1700s
  Kurrent entries (and fall back to visual zoom when column alignment or tax fractions matter).

## 3. Kansallisarkisto *Tuomiokirjat* MCP (`search_index`)
Use `search_index` on `suku-genealogy_kansallisarkisto` for HTR
full-text searches across digitized court books instead of manual paging.

- **Key document fields:** `aineistokokonaisuus`, `alkuvuosi`, `loppuvuosi`,
  `ay_id`, `file_id`, `url`, `teksti`.
- **Scope by court district:** Always filter `aineistokokonaisuus` with `match_phrase`
  (e.g. `"Etelä-Pohjanmaan"` or `"Pohjanmaan tuomiokunnan"`) to avoid noise from
  other provinces.
- **Avoid leading `*` wildcards:** They time out on the Elasticsearch backend. Use
  `prefix` (e.g. `{"prefix": {"teksti": "lehmäl"}}`), `match` with `fuzziness: 1`,
  or `match_phrase`.
- **Fetch full page text (not snippets):** Once you have `ay_id` and `file_id` from
  a hit, query with ONLY `term` filters on `ay_id` and `file_id` (no `match` on
  `teksti`) to retrieve the complete HTR transcription of the spread.

## 4. Persist Verified Transcriptions
- Always save transcribed Astia SAY / *henkikirja* scans via `save_page_analysis`
  using `astia_viewer_url` as `source_id` (stored under `analyses/astia/`) with
  linked `person_refs`.
