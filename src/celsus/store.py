"""The index: one SQLite file with chunk metadata, a full-text index and vectors."""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id         INTEGER PRIMARY KEY,
    path       TEXT NOT NULL UNIQUE,
    root       TEXT NOT NULL,
    mtime_ns   INTEGER NOT NULL,
    size       INTEGER NOT NULL,
    indexed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
    id         INTEGER PRIMARY KEY,
    file_id    INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    name       TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line   INTEGER NOT NULL,
    summary    TEXT NOT NULL DEFAULT '',
    embed_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_file ON chunks(file_id);
CREATE INDEX IF NOT EXISTS chunks_hash ON chunks(embed_hash);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    name, summary, path, idents, text,
    tokenize = "unicode61 remove_diacritics 2"
);
-- Vectors are cached by content hash, so unchanged functions in an edited
-- file are never embedded twice.
CREATE TABLE IF NOT EXISTS emb (
    hash  TEXT NOT NULL,
    model TEXT NOT NULL,
    vec   BLOB NOT NULL,
    PRIMARY KEY (hash, model)
) WITHOUT ROWID;
-- What you actually open from the results; used to rank those things higher.
CREATE TABLE IF NOT EXISTS opens (
    path        TEXT NOT NULL,
    name        TEXT NOT NULL,
    count       INTEGER NOT NULL DEFAULT 0,
    last_opened REAL NOT NULL,
    PRIMARY KEY (path, name)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def split_identifiers(text: str) -> str:
    """`DataLoader` -> `Data Loader`, so a search for "loader" finds it.
    snake_case is already split by the tokenizer."""
    parts = {
        _CAMEL.sub(" ", token)
        for token in _IDENT.findall(text)
        if _CAMEL.search(token)
    }
    return " ".join(sorted(parts))


class Store:
    def __init__(self, db_path: Path, *, threaded: bool = False):
        """`threaded` allows use from several threads; the caller must then
        serialise access with a lock."""
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path, timeout=30, check_same_thread=not threaded)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # -- files ------------------------------------------------------------- #

    def known_files(self) -> dict[str, tuple[int, int, int]]:
        """path -> (file_id, mtime_ns, size)"""
        rows = self.db.execute("SELECT id, path, mtime_ns, size FROM files")
        return {r["path"]: (r["id"], r["mtime_ns"], r["size"]) for r in rows}

    def file_signature(self, path: str) -> tuple[int, int] | None:
        """(mtime_ns, size) of the file as it was when indexed."""
        row = self.db.execute(
            "SELECT mtime_ns, size FROM files WHERE path = ?", (path,)).fetchone()
        return (row["mtime_ns"], row["size"]) if row else None

    def remove_file(self, path: str) -> None:
        row = self.db.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
        if row is None:
            return
        self.db.execute(
            "DELETE FROM chunks_fts WHERE rowid IN "
            "(SELECT id FROM chunks WHERE file_id = ?)",
            (row["id"],),
        )
        self.db.execute("DELETE FROM files WHERE id = ?", (row["id"],))

    def replace_file(self, path: str, root: str, mtime_ns: int, size: int,
                     chunks: list[dict]) -> None:
        """Atomically swap a file's chunks. Each chunk dict has kind, name,
        start_line, end_line, summary, text and embed_hash."""
        self.remove_file(path)
        file_id = self.db.execute(
            "INSERT INTO files (path, root, mtime_ns, size, indexed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (path, root, mtime_ns, size, time.time()),
        ).lastrowid
        for c in chunks:
            chunk_id = self.db.execute(
                "INSERT INTO chunks (file_id, kind, name, start_line, end_line, "
                "summary, embed_hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (file_id, c["kind"], c["name"], c["start_line"], c["end_line"],
                 c["summary"], c["embed_hash"]),
            ).lastrowid
            self.db.execute(
                "INSERT INTO chunks_fts (rowid, name, summary, path, idents, text) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (chunk_id, c["name"], c["summary"], path,
                 split_identifiers(c["name"] + " " + c["text"]), c["text"]),
            )

    # -- vectors ----------------------------------------------------------- #

    def missing_hashes(self, hashes: list[str], model: str) -> set[str]:
        missing = set(hashes)
        unique = list(missing)
        for i in range(0, len(unique), 500):
            batch = unique[i : i + 500]
            marks = ",".join("?" * len(batch))
            rows = self.db.execute(
                f"SELECT hash FROM emb WHERE model = ? AND hash IN ({marks})",
                [model, *batch],
            )
            missing.difference_update(r["hash"] for r in rows)
        return missing

    def hashes_without_vectors(self, model: str) -> list[str]:
        rows = self.db.execute(
            "SELECT DISTINCT c.embed_hash AS h FROM chunks c "
            "LEFT JOIN emb e ON e.hash = c.embed_hash AND e.model = ? "
            "WHERE e.hash IS NULL",
            (model,),
        )
        return [r["h"] for r in rows]

    def chunks_for_hashes(self, hashes: list[str]) -> dict[str, sqlite3.Row]:
        """One representative chunk (with its text) per hash, for embedding."""
        found: dict[str, sqlite3.Row] = {}
        for i in range(0, len(hashes), 500):
            batch = hashes[i : i + 500]
            marks = ",".join("?" * len(batch))
            rows = self.db.execute(
                "SELECT c.embed_hash, c.kind, c.name, c.summary, f.path, t.text "
                "FROM chunks c JOIN files f ON f.id = c.file_id "
                "JOIN chunks_fts t ON t.rowid = c.id "
                f"WHERE c.embed_hash IN ({marks})",
                batch,
            )
            for r in rows:
                found.setdefault(r["embed_hash"], r)
        return found

    def save_vectors(self, hashes: list[str], model: str, matrix: np.ndarray) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO emb (hash, model, vec) VALUES (?, ?, ?)",
            [(h, model, v.astype(np.float32).tobytes()) for h, v in zip(hashes, matrix)],
        )

    def vector_matrix(self, model: str) -> tuple[np.ndarray, np.ndarray]:
        """(chunk ids, matrix) for every chunk that has a vector."""
        rows = self.db.execute(
            "SELECT c.id, e.vec FROM chunks c "
            "JOIN emb e ON e.hash = c.embed_hash AND e.model = ?",
            (model,),
        ).fetchall()
        if not rows:
            return np.zeros(0, dtype=np.int64), np.zeros((0, 0), dtype=np.float32)
        ids = np.fromiter((r["id"] for r in rows), dtype=np.int64, count=len(rows))
        matrix = np.frombuffer(b"".join(r["vec"] for r in rows), dtype=np.float32)
        return ids, matrix.reshape(len(rows), -1)

    def prune_vectors(self) -> int:
        cursor = self.db.execute(
            "DELETE FROM emb WHERE hash NOT IN (SELECT embed_hash FROM chunks)"
        )
        return cursor.rowcount

    # -- search helpers ---------------------------------------------------- #

    def keyword_hits(self, match: str, limit: int) -> list[tuple[int, float]]:
        """(chunk id, BM25 relevance) best first; relevance is positive."""
        try:
            rows = self.db.execute(
                "SELECT rowid, -bm25(chunks_fts, 8.0, 4.0, 2.0, 2.0, 1.0) AS score "
                "FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY score DESC LIMIT ?",
                (match, limit),
            )
            return [(r["rowid"], r["score"]) for r in rows]
        except sqlite3.OperationalError:
            return []

    def chunk_rows(self, ids: list[int]) -> dict[int, sqlite3.Row]:
        found: dict[int, sqlite3.Row] = {}
        for i in range(0, len(ids), 500):
            batch = ids[i : i + 500]
            marks = ",".join("?" * len(batch))
            rows = self.db.execute(
                "SELECT c.id, c.kind, c.name, c.start_line, c.end_line, c.summary, "
                "f.path, t.text, COALESCE(o.count, 0) AS opens "
                "FROM chunks c JOIN files f ON f.id = c.file_id "
                "JOIN chunks_fts t ON t.rowid = c.id "
                "LEFT JOIN opens o ON o.path = f.path AND o.name = c.name "
                f"WHERE c.id IN ({marks})",
                batch,
            )
            found.update({r["id"]: r for r in rows})
        return found

    def record_open(self, path: str, name: str) -> None:
        self.db.execute(
            "INSERT INTO opens (path, name, count, last_opened) VALUES (?, ?, 1, ?) "
            "ON CONFLICT (path, name) DO UPDATE SET "
            "count = count + 1, last_opened = excluded.last_opened",
            (path, name, time.time()),
        )
        self.db.commit()

    # -- meta -------------------------------------------------------------- #

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
        )

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def stats(self) -> dict:
        one = lambda sql: self.db.execute(sql).fetchone()[0]
        kinds = self.db.execute(
            "SELECT kind, COUNT(*) AS n FROM chunks GROUP BY kind ORDER BY n DESC"
        )
        return {
            "files": one("SELECT COUNT(*) FROM files"),
            "chunks": one("SELECT COUNT(*) FROM chunks"),
            "vectors": one("SELECT COUNT(*) FROM emb"),
            "kinds": {r["kind"]: r["n"] for r in kinds},
        }
