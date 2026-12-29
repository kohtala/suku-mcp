from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import parse_qs, urlparse

from mcp.server.mcpserver import MCPServer

from . import riksarkivet


def _default_user_data_analyses_dir() -> Path:
    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data_home:
        return Path(xdg_data_home) / "suku-mcp" / "analyses"
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "suku-mcp" / "analyses"
    return Path.home() / ".local" / "share" / "suku-mcp" / "analyses"


def resolve_analyses_dir() -> Path:
    """Resolve the analyses directory with deterministic precedence.

    1. Explicit `SUKU_ANALYSES_DIR` env var override.
    2. User-data fallback (`$XDG_DATA_HOME/suku-mcp/analyses`, `%LOCALAPPDATA%\\suku-mcp\\analyses`,
       or `~/.local/share/suku-mcp/analyses`).
    """
    override = os.environ.get("SUKU_ANALYSES_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return _default_user_data_analyses_dir()


DEFAULT_ANALYSES_DIR = resolve_analyses_dir()


class PersonRef(TypedDict, total=False):
    gedcom: str
    xref: str
    name: str
    role: str
    box: list[float]


class PageLink(TypedDict, total=False):
    direction: str
    label: str
    target_source_id: str
    for_xref: str


class AnalysisEntry(TypedDict):
    analysis_id: str
    analysis_type: str
    coverage: str
    crop_box: str
    subjects: list[str]
    person_refs: list[PersonRef]
    page_links: list[PageLink]
    content: str
    notes: str
    updated_at: str


class PageAnalysisRecord(TypedDict):
    source_id: str
    source_kind: str
    parish: str
    book: str
    page: str
    citation: str
    image_url: str
    analyses: list[AnalysisEntry]
    file_path: str


class AnalysisSummary(TypedDict):
    analysis_id: str
    analysis_type: str
    coverage: str
    crop_box: str
    subjects: list[str]
    person_refs: list[PersonRef]
    updated_at: str


class SearchHit(TypedDict):
    source_id: str
    source_kind: str
    parish: str
    book: str
    page: str
    citation: str
    image_url: str
    file_path: str
    analysis: AnalysisEntry


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_sshy_ids(source_id: str) -> tuple[str, str] | None:
    """Return (bid, pnum) if source_id is an SSHY viewer URL or 'bid=...,pnum=...'."""
    parsed = urlparse(source_id.strip())
    qs = parse_qs(parsed.query)
    if "bid" in qs and "pnum" in qs:
        bid = qs["bid"][0].strip()
        pnum = qs["pnum"][0].strip()
        if bid.isdigit() and pnum.isdigit():
            return bid, pnum
    m = re.search(r"bid=(\d+).*?pnum=(\d+)", source_id)
    if m:
        return m.group(1), m.group(2)
    return None


def _parse_astia_ids(source_id: str) -> tuple[str, str] | None:
    """Return (aineisto_id, file_id) if source_id is a Digihakemisto /item/ or Astia URL."""
    cleaned = source_id.strip()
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
    return None


def normalize_source_id(source_id: str) -> tuple[str, str]:
    """Return (canonical_source_id, source_kind)."""
    cleaned = source_id.strip()
    if not cleaned:
        raise ValueError("source_id must be a non-empty URL, SSHY page reference, or image path.")
    sshy = _parse_sshy_ids(cleaned)
    if sshy:
        bid, pnum = sshy
        return (
            f"https://www.sukuhistoria.fi/sshy/sivut/jasenille/paikat.php?bid={bid}&pnum={pnum}",
            "sshy",
        )
    astia = _parse_astia_ids(cleaned)
    if astia:
        aid, fid = astia
        return (
            f"https://astia.narc.fi/uusiastia/viewer/?fileId={fid}&aineistoId={aid}",
            "astia",
        )
    ra_id = riksarkivet.parse_bild_id(cleaned)
    if ra_id:
        return riksarkivet.viewer_url_for(ra_id), "riksarkivet"
    if cleaned.startswith(("http://", "https://")):
        return cleaned, "image"
    return cleaned.replace("\\", "/"), "image"


def _slugify(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    return (slug[:max_len] or "item").rstrip("_")


def record_path_for(source_id: str, analyses_dir: Path | None = None) -> Path:
    target_dir = analyses_dir if analyses_dir is not None else resolve_analyses_dir()
    canonical, kind = normalize_source_id(source_id)
    if kind == "sshy":
        sshy = _parse_sshy_ids(canonical)
        assert sshy is not None
        bid, pnum = sshy
        return target_dir / "sshy" / f"bid_{bid}" / f"pnum_{pnum}.json"
    if kind == "astia":
        astia = _parse_astia_ids(canonical)
        assert astia is not None
        aid, fid = astia
        return target_dir / "astia" / f"unit_{aid}" / f"file_{fid}.json"
    if kind == "riksarkivet":
        ra_id = riksarkivet.parse_bild_id(canonical)
        assert ra_id is not None
        if "_" in ra_id:
            vol_id = ra_id.split("_", 1)[0]
            return target_dir / "riksarkivet" / vol_id / f"{ra_id}.json"
        return target_dir / "riksarkivet" / f"{ra_id}.json"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:10]
    tail = Path(urlparse(canonical).path or canonical).stem
    slug = _slugify(tail)
    return target_dir / "images" / f"{slug}_{digest}.json"


def _rel_display(path: Path, analyses_dir: Path) -> str:
    try:
        return path.relative_to(analyses_dir.parent).as_posix()
    except ValueError:
        return path.as_posix()


def _normalize_subjects(subjects: list[str] | str) -> list[str]:
    if isinstance(subjects, str):
        raw = [s.strip() for s in re.split(r"[;\n,]+", subjects)]
    else:
        raw = [str(s).strip() for s in subjects]
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        if item and item.lower() not in seen:
            seen.add(item.lower())
            out.append(item)
    return out


def _parse_json_list(value: list[dict[str, Any]] | str, field_name: str) -> list[dict[str, Any]]:
    if not value:
        return []
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return []
        parsed = json.loads(cleaned)
        if not isinstance(parsed, list):
            raise ValueError(f"{field_name} JSON must be a list of objects.")
        return [dict(item) for item in parsed if isinstance(item, dict)]
    return [dict(item) for item in value if isinstance(item, dict)]


def _normalize_person_refs(person_refs: list[dict[str, Any]] | str) -> list[PersonRef]:
    items = _parse_json_list(person_refs, "person_refs")
    out: list[PersonRef] = []
    seen: set[tuple[str, str, str]] = set()
    for item in items:
        gedcom = str(item.get("gedcom", "")).strip().replace("\\", "/")
        xref = str(item.get("xref", "")).strip()
        name = str(item.get("name", "")).strip()
        role = str(item.get("role", "subject")).strip().lower() or "subject"
        if not (xref or name):
            continue
        key = (gedcom.lower(), xref.upper(), name.lower())
        if key in seen:
            continue
        seen.add(key)
        ref: PersonRef = {
            "gedcom": gedcom,
            "xref": xref,
            "name": name,
            "role": role,
        }
        box = item.get("box")
        if isinstance(box, list) and len(box) == 4:
            ref["box"] = [round(float(v), 4) for v in box]
        out.append(ref)
    out.sort(key=lambda r: (r.get("gedcom", ""), r.get("xref", ""), r.get("name", "")))
    return out


def _normalize_page_links(page_links: list[dict[str, Any]] | str) -> list[PageLink]:
    items = _parse_json_list(page_links, "page_links")
    out: list[PageLink] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in items:
        direction = str(item.get("direction", "related")).strip().lower() or "related"
        if direction not in {"from", "to", "related"}:
            direction = "related"
        label = str(item.get("label", "")).strip()
        raw_target = str(item.get("target_source_id", "")).strip()
        target = normalize_source_id(raw_target)[0] if raw_target else ""
        for_xref = str(item.get("for_xref", "")).strip()
        if not (label or target):
            continue
        key = (direction, label.lower(), target.lower(), for_xref.upper())
        if key in seen:
            continue
        seen.add(key)
        link: PageLink = {
            "direction": direction,
            "label": label,
            "target_source_id": target,
        }
        if for_xref:
            link["for_xref"] = for_xref
        out.append(link)
    out.sort(key=lambda l: (l.get("direction", ""), l.get("label", ""), l.get("target_source_id", "")))
    return out


def _read_json(path: Path, analyses_dir: Path) -> PageAnalysisRecord | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    for entry in data.get("analyses", []):
        entry.setdefault("person_refs", [])
        entry.setdefault("page_links", [])
    data["file_path"] = _rel_display(path, analyses_dir)
    return data


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serializable = {k: v for k, v in data.items() if k != "file_path"}
    text = json.dumps(serializable, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def save_analysis(
    source_id: str,
    content: str,
    *,
    analysis_type: str = "transcription",
    coverage: str = "partial",
    crop_box: str = "",
    subjects: list[str] | str = "",
    person_refs: list[dict[str, Any]] | str = "",
    page_links: list[dict[str, Any]] | str = "",
    notes: str = "",
    analysis_id: str = "",
    parish: str = "",
    book: str = "",
    page: str = "",
    citation: str = "",
    image_url: str = "",
    analyses_dir: Path | None = None,
) -> PageAnalysisRecord:
    """Save or update an analysis entry in the Git-tracked JSON store."""
    target_dir = analyses_dir if analyses_dir is not None else resolve_analyses_dir()
    canonical, kind = normalize_source_id(source_id)
    cleaned_content = content.strip()
    if not cleaned_content:
        raise ValueError("content must be non-empty.")

    cleaned_type = analysis_type.strip().lower() or "transcription"
    cleaned_coverage = coverage.strip().lower() or "partial"
    if cleaned_coverage not in {"partial", "full"}:
        raise ValueError("coverage must be 'partial' or 'full'.")

    cleaned_crop = crop_box.strip()
    entry_id = analysis_id.strip() or (
        f"{cleaned_type}:{cleaned_crop}" if cleaned_crop else f"{cleaned_type}:{cleaned_coverage}"
    )
    subject_list = _normalize_subjects(subjects)
    refs_list = _normalize_person_refs(person_refs)
    links_list = _normalize_page_links(page_links)

    path = record_path_for(canonical, target_dir)
    existing = _read_json(path, target_dir)
    if existing is None:
        record: dict[str, Any] = {
            "source_id": canonical,
            "source_kind": kind,
            "parish": parish.strip(),
            "book": book.strip(),
            "page": page.strip(),
            "citation": citation.strip(),
            "image_url": image_url.strip(),
            "analyses": [],
        }
    else:
        record = dict(existing)
        if parish.strip():
            record["parish"] = parish.strip()
        if book.strip():
            record["book"] = book.strip()
        if page.strip():
            record["page"] = page.strip()
        if citation.strip():
            record["citation"] = citation.strip()
        if image_url.strip():
            record["image_url"] = image_url.strip()

    analyses: list[AnalysisEntry] = list(record.get("analyses", []))
    prev_entry: AnalysisEntry | None = None
    prev_idx = -1
    for idx, item in enumerate(analyses):
        if item.get("analysis_id") == entry_id:
            prev_entry = item
            prev_idx = idx
            break

    # Preserve existing links/subjects if not re-supplied on an update
    if prev_entry is not None:
        if not subject_list:
            subject_list = list(prev_entry.get("subjects", []))
        if not refs_list:
            refs_list = list(prev_entry.get("person_refs", []))
        if not links_list:
            links_list = list(prev_entry.get("page_links", []))

    new_entry: AnalysisEntry = {
        "analysis_id": entry_id,
        "analysis_type": cleaned_type,
        "coverage": cleaned_coverage,
        "crop_box": cleaned_crop,
        "subjects": subject_list,
        "person_refs": refs_list,
        "page_links": links_list,
        "content": cleaned_content,
        "notes": notes.strip(),
        "updated_at": _utc_now_iso(),
    }

    if prev_idx >= 0:
        analyses[prev_idx] = new_entry
    else:
        analyses.append(new_entry)
    analyses.sort(key=lambda a: (a.get("analysis_type", ""), a.get("analysis_id", "")))
    record["analyses"] = analyses

    _write_json(path, record)
    record["file_path"] = _rel_display(path, target_dir)
    return record  # type: ignore[return-value]


def get_analysis(
    source_id: str,
    *,
    analysis_type: str = "",
    analyses_dir: Path | None = None,
) -> PageAnalysisRecord | None:
    """Return the saved analysis record for a page/image, or None if not yet analyzed."""
    target_dir = analyses_dir if analyses_dir is not None else resolve_analyses_dir()
    path = record_path_for(source_id, target_dir)
    record = _read_json(path, target_dir)
    if record is None:
        return None
    if analysis_type.strip():
        target = analysis_type.strip().lower()
        filtered = [a for a in record["analyses"] if a.get("analysis_type", "").lower() == target]
        return {**record, "analyses": filtered}
    return record


def summarize_saved_analyses(
    source_id: str,
    *,
    analyses_dir: Path | None = None,
) -> list[AnalysisSummary]:
    """Return lightweight metadata about saved analyses for a page (for get_page_info hints)."""
    target_dir = analyses_dir if analyses_dir is not None else resolve_analyses_dir()
    record = get_analysis(source_id, analyses_dir=target_dir)
    if not record:
        return []
    return [
        {
            "analysis_id": a["analysis_id"],
            "analysis_type": a["analysis_type"],
            "coverage": a["coverage"],
            "crop_box": a["crop_box"],
            "subjects": a["subjects"],
            "person_refs": a.get("person_refs", []),
            "updated_at": a["updated_at"],
        }
        for a in record.get("analyses", [])
    ]


def _iter_records(analyses_dir: Path | None = None) -> list[PageAnalysisRecord]:
    target_dir = analyses_dir if analyses_dir is not None else resolve_analyses_dir()
    if not target_dir.exists():
        return []
    records: list[PageAnalysisRecord] = []
    for path in sorted(target_dir.rglob("*.json")):
        rec = _read_json(path, target_dir)
        if rec is not None:
            records.append(rec)
    return records


def _tokens_match(query: str, *fields: str) -> bool:
    tokens = [t for t in query.strip().lower().split() if t]
    if not tokens:
        return True
    haystack = " ".join(fields).lower()
    return all(tok in haystack for tok in tokens)


def search_analyses(
    query: str = "",
    *,
    parish: str = "",
    book: str = "",
    analysis_type: str = "",
    source_kind: str = "",
    limit: int = 50,
    analyses_dir: Path | None = None,
) -> dict[str, Any]:
    """Search across all Git-tracked page and image analyses."""
    target_dir = analyses_dir if analyses_dir is not None else resolve_analyses_dir()
    hits: list[SearchHit] = []
    type_filter = analysis_type.strip().lower()
    kind_filter = source_kind.strip().lower()

    for rec in _iter_records(target_dir):
        if kind_filter and rec.get("source_kind", "").lower() != kind_filter:
            continue
        if parish.strip() and not _tokens_match(parish, rec.get("parish", ""), rec.get("citation", "")):
            continue
        if book.strip() and not _tokens_match(
            book, rec.get("book", ""), rec.get("citation", ""), rec.get("source_id", "")
        ):
            continue

        for entry in rec.get("analyses", []):
            if type_filter and entry.get("analysis_type", "").lower() != type_filter:
                continue
            ref_text = " ".join(
                f"{r.get('gedcom', '')} {r.get('xref', '')} {r.get('name', '')}"
                for r in entry.get("person_refs", [])
            )
            link_text = " ".join(
                f"{l.get('label', '')} {l.get('target_source_id', '')}"
                for l in entry.get("page_links", [])
            )
            if not _tokens_match(
                query,
                rec.get("source_id", ""),
                rec.get("parish", ""),
                rec.get("book", ""),
                rec.get("page", ""),
                rec.get("citation", ""),
                entry.get("analysis_type", ""),
                " ".join(entry.get("subjects", [])),
                ref_text,
                link_text,
                entry.get("content", ""),
                entry.get("notes", ""),
            ):
                continue
            hits.append(
                {
                    "source_id": rec["source_id"],
                    "source_kind": rec["source_kind"],
                    "parish": rec["parish"],
                    "book": rec["book"],
                    "page": rec["page"],
                    "citation": rec["citation"],
                    "image_url": rec.get("image_url", ""),
                    "file_path": rec["file_path"],
                    "analysis": entry,
                }
            )

    total = len(hits)
    truncated = limit > 0 and total > limit
    return {
        "analyses_dir": str(target_dir),
        "query": query,
        "total_matches": total,
        "truncated": truncated,
        "items": hits[:limit] if limit > 0 else hits,
    }


def get_person_pages(
    *,
    xref: str = "",
    gedcom: str = "",
    name: str = "",
    analyses_dir: Path | None = None,
) -> dict[str, Any]:
    """
    Return all analyzed pages/images linked to a person (by GEDCOM `xref` and optional `gedcom`
    filename, or by `name` substring match across `person_refs`). Ideal for person-centric
    navigation and interactive book overlays.
    """
    target_dir = analyses_dir if analyses_dir is not None else resolve_analyses_dir()
    target_xref = xref.strip().upper()
    target_gedcom = gedcom.strip().lower().replace("\\", "/")
    target_name = name.strip().lower()
    if not (target_xref or target_name):
        raise ValueError("Provide at least `xref` (e.g. '@I1@') or `name`.")

    matches: list[dict[str, Any]] = []
    for rec in _iter_records(target_dir):
        for entry in rec.get("analyses", []):
            for ref in entry.get("person_refs", []):
                if target_xref and ref.get("xref", "").upper() != target_xref:
                    continue
                if target_gedcom and target_gedcom not in ref.get("gedcom", "").lower():
                    continue
                if target_name and target_name not in ref.get("name", "").lower():
                    continue
                matches.append(
                    {
                        "source_id": rec["source_id"],
                        "source_kind": rec["source_kind"],
                        "parish": rec["parish"],
                        "book": rec["book"],
                        "page": rec["page"],
                        "citation": rec["citation"],
                        "image_url": rec.get("image_url", ""),
                        "file_path": rec["file_path"],
                        "analysis_id": entry["analysis_id"],
                        "crop_box": entry["crop_box"],
                        "person_ref": ref,
                        "page_links": entry.get("page_links", []),
                        "content": entry["content"],
                        "notes": entry["notes"],
                    }
                )

    matches.sort(key=lambda m: (m.get("book", ""), m.get("page", ""), m.get("source_id", "")))
    return {
        "gedcom": gedcom,
        "xref": xref,
        "name": name,
        "total_pages": len(matches),
        "items": matches,
    }


def list_analyzed_pages(
    *,
    parish: str = "",
    book: str = "",
    source_kind: str = "",
    limit: int = 200,
    analyses_dir: Path | None = None,
) -> dict[str, Any]:
    """List all pages/images that have saved analyses in the Git-tracked store."""
    target_dir = analyses_dir if analyses_dir is not None else resolve_analyses_dir()
    items: list[dict[str, Any]] = []
    kind_filter = source_kind.strip().lower()

    for rec in _iter_records(target_dir):
        if kind_filter and rec.get("source_kind", "").lower() != kind_filter:
            continue
        if parish.strip() and not _tokens_match(parish, rec.get("parish", ""), rec.get("citation", "")):
            continue
        if book.strip() and not _tokens_match(
            book, rec.get("book", ""), rec.get("citation", ""), rec.get("source_id", "")
        ):
            continue

        analyses = rec.get("analyses", [])
        all_subjects: list[str] = []
        all_xrefs: list[str] = []
        for a in analyses:
            for s in a.get("subjects", []):
                if s not in all_subjects:
                    all_subjects.append(s)
            for r in a.get("person_refs", []):
                tag = f"{r.get('gedcom', '')}:{r.get('xref', '')}".strip(":")
                if tag and tag not in all_xrefs:
                    all_xrefs.append(tag)

        items.append(
            {
                "source_id": rec["source_id"],
                "source_kind": rec["source_kind"],
                "parish": rec["parish"],
                "book": rec["book"],
                "page": rec["page"],
                "citation": rec["citation"],
                "image_url": rec.get("image_url", ""),
                "file_path": rec["file_path"],
                "analysis_count": len(analyses),
                "coverages": sorted({a.get("coverage", "") for a in analyses}),
                "analysis_types": sorted({a.get("analysis_type", "") for a in analyses}),
                "subjects": all_subjects,
                "person_xrefs": all_xrefs,
            }
        )

    total = len(items)
    truncated = limit > 0 and total > limit
    return {
        "analyses_dir": str(target_dir),
        "total_pages": total,
        "truncated": truncated,
        "items": items[:limit] if limit > 0 else items,
    }


def register_tools(
    mcp: MCPServer,
    *,
    viewer_metadata: Callable[[str], tuple[str, str]],
) -> None:
    """Register Git-tracked page-analysis MCP tools on the given MCPServer.

    `viewer_metadata(canonical_source_id)` returns a cached `(citation, image_url)` pair for
    SSHY viewer URLs so saved analyses can be enriched without importing the SSHY module.
    """

    @mcp.tool(name="get_page_analysis")
    def tool_get_page_analysis(
        source_id: str,
        analysis_type: str = "",
    ) -> dict[str, Any]:
        """
        Check the Git-tracked JSON analysis store (`analyses/`) for saved transcriptions or other
        image analyses of a specific SSHY page URL (`paikat.php?bid=...&pnum=...`) or arbitrary
        image URL/path. Call this before `fetch_image` to avoid re-reading already-analyzed pages.
        """
        record = get_analysis(source_id, analysis_type=analysis_type)
        if record is None:
            canonical, kind = normalize_source_id(source_id)
            return {
                "found": False,
                "source_id": canonical,
                "source_kind": kind,
                "analyses": [],
            }
        return {"found": True, **record}


    @mcp.tool(name="save_page_analysis")
    def tool_save_page_analysis(
        source_id: str,
        content: str,
        analysis_type: str = "transcription",
        coverage: str = "partial",
        crop_box: str = "",
        subjects: str = "",
        person_refs: str = "",
        page_links: str = "",
        notes: str = "",
        analysis_id: str = "",
        parish: str = "",
        book: str = "",
        page: str = "",
        citation: str = "",
        image_url: str = "",
    ) -> PageAnalysisRecord:
        """
        Save or update a page transcription or other image analysis in the Git-tracked JSON store
        (`analyses/sshy/bid_<bid>/pnum_<pnum>.json` for SSHY pages, or `analyses/images/<slug>.json`
        for any other image).

        - `source_id`: SSHY viewer URL (`paikat.php?bid=...&pnum=...`), image URL, or repo-relative path.
        - `content`: Verbatim transcription or structured textual result of the image analysis.
        - `analysis_type`: e.g. `'transcription'`, `'translation'`, `'layout'`, `'photo_analysis'`, `'map'`.
        - `coverage`: `'partial'` (specific household/crop) or `'full'` (entire page/image analyzed).
        - `crop_box`: Normalized crop coordinates if partial, e.g. `'0.15,0.34,0.80,0.53'`.
        - `subjects`: Comma/semicolon/newline-separated names, farms, or topics found in the image.
        - `person_refs`: Optional JSON array of linked GEDCOM persons, e.g.
          `'[{"gedcom":"kauhajoki_kaisa_sofia_viktor.ged","xref":"@I1@","name":"Viktor Abelsson Hedrén","role":"subject","box":[0.15,0.34,0.80,0.39]}]'`.
        - `page_links`: Optional JSON array of cross-page links (`from`/`to`/`related`), e.g.
          `'[{"direction":"from","label":"214/1884","target_source_id":"https://...&pnum=218","for_xref":"@I1@"}]'`.
        - `analysis_id`: Optional stable key; defaults to `<analysis_type>:<crop_box|coverage>`.
        """
        resolved_citation = citation.strip()
        resolved_image_url = image_url.strip()
        if not resolved_citation or not resolved_image_url:
            canonical, kind = normalize_source_id(source_id)
            if kind == "sshy":
                cached_citation, cached_image_url = viewer_metadata(canonical)
                resolved_citation = resolved_citation or cached_citation
                resolved_image_url = resolved_image_url or cached_image_url

        return save_analysis(
            source_id=source_id,
            content=content,
            analysis_type=analysis_type,
            coverage=coverage,
            crop_box=crop_box,
            subjects=subjects,
            person_refs=person_refs,
            page_links=page_links,
            notes=notes,
            analysis_id=analysis_id,
            parish=parish,
            book=book,
            page=page,
            citation=resolved_citation,
            image_url=resolved_image_url,
        )


    @mcp.tool(name="get_person_pages")
    def tool_get_person_pages(
        xref: str = "",
        gedcom: str = "",
        name: str = "",
    ) -> dict[str, Any]:
        """
        Return all analyzed pages/images linked to a specific person across GEDCOM files (by `xref`
        such as `'@I1@'` and optional `gedcom` filename, or by `name`), including `image_url`,
        `crop_box`, `person_ref` (with optional row `box`), and `page_links` for book navigation.
        """
        return get_person_pages(
            xref=xref,
            gedcom=gedcom,
            name=name,
        )


    @mcp.tool(name="search_analyses")
    def tool_search_analyses(
        query: str = "",
        parish: str = "",
        book: str = "",
        analysis_type: str = "",
        source_kind: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        """
        Search across all Git-tracked page transcriptions and image analyses (`analyses/`) by
        space-separated tokens (matched case-insensitively across names, subjects, content, notes,
        parish, book, page, and citations).
        """
        return search_analyses(
            query=query,
            parish=parish,
            book=book,
            analysis_type=analysis_type,
            source_kind=source_kind,
            limit=limit,
        )


    @mcp.tool(name="list_analyzed_pages")
    def tool_list_analyzed_pages(
        parish: str = "",
        book: str = "",
        source_kind: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        """
        List all SSHY pages and images that have saved analyses in the Git-tracked `analyses/` store,
        showing coverage (`partial`/`full`), analysis types, and indexed subjects.
        """
        return list_analyzed_pages(
            parish=parish,
            book=book,
            source_kind=source_kind,
            limit=limit,
        )
