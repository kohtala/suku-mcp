from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from types import TracebackType
from typing import TypedDict

from mcp.server.mcpserver import MCPServer

CACHE_DIR = Path(
    os.environ.get("SUKU_CACHE_DIR")
    or os.environ.get("SSHY_CACHE_DIR")
    or (Path.home() / ".cache" / "suku-mcp")
)
DB_PATH = CACHE_DIR / "cache.db"


class InvalidatedEntry(TypedDict):
    url: str
    title: str
    suffix: str


class InvalidationResult(TypedDict):
    query: str
    include_images: bool
    invalidated_count: int
    entries: list[InvalidatedEntry]


class Cache:
    """Thread-safe ephemeral HTTP cache backed by disk files and a single SQLite connection.

    Use as a context manager (`with cache:`) around the server lifecycle so the SQLite
    database is opened and initialized once on entry and closed cleanly on exit.
    """

    def __init__(self, cache_dir: Path = CACHE_DIR, db_path: Path | None = None) -> None:
        self.cache_dir = Path(cache_dir)
        self.db_path = Path(db_path) if db_path is not None else self.cache_dir / "cache.db"
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def open(self) -> Cache:
        with self._lock:
            if self._conn is not None:
                return self
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache_entries (
                    filename TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    suffix TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    etag TEXT NOT NULL DEFAULT '',
                    last_modified TEXT NOT NULL DEFAULT '',
                    fetched_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_url ON cache_entries(url)")
            conn.commit()
            self._conn = conn
            return self

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> Cache:
        return self.open()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    def path_for(self, filename: str) -> Path:
        return self.cache_dir / filename

    def write_atomic(self, filename: str, data: bytes) -> float:
        """Atomically write cached bytes to disk and return the resulting mtime."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self.cache_dir / filename
        tmp_path = self.cache_dir / f"{filename}.{os.getpid()}.tmp"
        tmp_path.write_bytes(data)
        tmp_path.replace(cache_path)
        return cache_path.stat().st_mtime

    def record_entry(
        self,
        filename: str,
        url: str,
        suffix: str,
        fetched_at: float,
        *,
        title: str = "",
        etag: str = "",
        last_modified: str = "",
    ) -> None:
        """Insert or update a cached HTTP entry."""
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """
                INSERT INTO cache_entries
                    (filename, url, suffix, title, etag, last_modified, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(filename) DO UPDATE SET
                    url = excluded.url,
                    suffix = excluded.suffix,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE cache_entries.title END,
                    etag = CASE WHEN excluded.etag != '' THEN excluded.etag ELSE cache_entries.etag END,
                    last_modified = CASE
                        WHEN excluded.last_modified != '' THEN excluded.last_modified
                        ELSE cache_entries.last_modified
                    END,
                    fetched_at = excluded.fetched_at
                """,
                (filename, url, suffix, title, etag, last_modified, fetched_at),
            )
            conn.commit()

    def ensure_registered(
        self,
        filename: str,
        url: str,
        suffix: str,
        mtime: float,
        *,
        title: str = "",
    ) -> None:
        """Register an existing cache file if not yet tracked in cache_entries."""
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """
                INSERT OR IGNORE INTO cache_entries (filename, url, suffix, title, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (filename, url, suffix, title, mtime),
            )
            conn.commit()

    def record_title(self, filename: str, title: str) -> None:
        """Update the cached title for an entry."""
        if not title:
            return
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                "UPDATE cache_entries SET title = ? WHERE filename = ?",
                (title, filename),
            )
            conn.commit()

    def get_title(self, filename: str) -> str:
        """Return the cached title for an entry, or empty string if absent."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT title FROM cache_entries WHERE filename = ?",
                (filename,),
            ).fetchone()
        return str(row["title"]) if row and row["title"] else ""

    def get_conditional_headers(self, filename: str) -> dict[str, str]:
        """Return If-None-Match / If-Modified-Since headers for a cached entry, if available."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT etag, last_modified FROM cache_entries WHERE filename = ?",
                (filename,),
            ).fetchone()
        if row is None:
            return {}
        headers: dict[str, str] = {}
        if row["etag"]:
            headers["If-None-Match"] = str(row["etag"])
        if row["last_modified"]:
            headers["If-Modified-Since"] = str(row["last_modified"])
        return headers

    def invalidate(
        self,
        query: str,
        *,
        include_images: bool = False,
    ) -> list[dict[str, str]]:
        """Delete matching cached files and their database rows."""
        tokens = [t for t in query.lower().split() if t]
        with self._lock:
            conn = self._get_conn()
            if include_images:
                rows = conn.execute(
                    "SELECT filename, url, suffix, title FROM cache_entries"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT filename, url, suffix, title FROM cache_entries WHERE suffix = '.html'"
                ).fetchall()

            matched_filenames: list[str] = []
            removed_entries: list[dict[str, str]] = []
            for row in rows:
                url = str(row["url"])
                title = str(row["title"])
                suffix = str(row["suffix"])
                if query != "*":
                    haystack = f"{url} {title}".lower()
                    if not all(tok in haystack for tok in tokens):
                        continue
                matched_filenames.append(str(row["filename"]))
                removed_entries.append({"url": url, "title": title, "suffix": suffix})

            for fname in matched_filenames:
                (self.cache_dir / fname).unlink(missing_ok=True)
                conn.execute("DELETE FROM cache_entries WHERE filename = ?", (fname,))
            conn.commit()
        return removed_entries


def register_tools(mcp: MCPServer, *, cache: Cache) -> None:
    """Register cache management MCP tools on the given MCPServer."""

    @mcp.tool()
    def invalidate_cache(
        query: str,
        include_images: bool = False,
    ) -> InvalidationResult:
        """
        Invalidate cached SSHY pages matching `query` (matched against URL and page title/citation,
        case-insensitive multi-token search — e.g. `'kauhajoki'`, `'plid=180'`, `'bid=51660'`, or `'*'`
        to invalidate all cached HTML pages).

        By default (`include_images=False`), only cached `.html` index/viewer/search pages are removed
        while immutable `.jpg` scans are preserved. Set `include_images=True` to remove matching
        cached images as well.
        """
        cleaned = query.strip()
        if not cleaned:
            raise ValueError(
                "Provide a non-empty query (e.g. 'kauhajoki', 'plid=180', 'bid=51660', "
                "a URL, or '*' to invalidate all cached pages)."
            )

        removed_entries = cache.invalidate(cleaned, include_images=include_images)

        return {
            "query": cleaned,
            "include_images": include_images,
            "invalidated_count": len(removed_entries),
            "entries": removed_entries,
        }
