"""Incremental indexing: only files whose size or modification time changed
are re-read, and only chunks whose content changed are re-embedded."""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Callable, Iterator

from .config import Config
from .embed import Embedder, embedding_text
from .extract import NOTEBOOK_EXTS, SUPPORTED_EXTS, extract
from .store import Store

EMBED_BATCH = 64


@dataclass
class IndexStats:
    scanned: int = 0
    updated: int = 0
    removed: int = 0
    embedded: int = 0
    failed: int = 0
    seconds: float = 0.0

    @property
    def changed(self) -> bool:
        return bool(self.updated or self.removed or self.embedded)


def _matches(name: str, patterns: list[str]) -> bool:
    lowered = name.lower()
    return any(fnmatch(lowered, p.lower()) for p in patterns)


def iter_files(config: Config) -> Iterator[tuple[Path, str]]:
    """Yield (file, root) for every indexable file under the configured roots."""
    seen: set[str] = set()
    for root in config.all_roots():
        if not root.is_dir():
            continue
        for directory, subdirs, filenames in os.walk(root):
            # Prune excluded folders and any virtual environment in place.
            subdirs[:] = [
                d for d in subdirs
                if not _matches(d, config.exclude_dirs)
                and not os.path.exists(os.path.join(directory, d, "pyvenv.cfg"))
            ]
            for filename in filenames:
                ext = os.path.splitext(filename)[1].lower()
                if ext not in SUPPORTED_EXTS or _matches(filename, config.exclude_files):
                    continue
                path = os.path.join(directory, filename)
                if path in seen:
                    continue
                seen.add(path)
                yield Path(path), str(root)


def _too_big(path: Path, size: int, config: Config) -> bool:
    limit = config.max_notebook_mb if path.suffix.lower() in NOTEBOOK_EXTS \
        else config.max_file_mb
    return size > limit * 1024 * 1024


def run_index(
    config: Config,
    store: Store,
    get_embedder: Callable[[], Embedder],
    *,
    full: bool = False,
    progress: Callable[[str], None] = lambda message: None,
) -> IndexStats:
    """Bring the index in line with the disk. `get_embedder` is only called
    when there is something new to embed, so idle runs never load the model."""
    started = time.time()
    stats = IndexStats()
    known = store.known_files()
    present: set[str] = set()

    for path, root in iter_files(config):
        key = str(path)
        try:
            info = path.stat()
        except OSError:
            continue
        if _too_big(path, info.st_size, config):
            continue
        present.add(key)
        stats.scanned += 1
        previous = known.get(key)
        if not full and previous and previous[1:] == (info.st_mtime_ns, info.st_size):
            continue
        try:
            chunks = extract(path)
        except Exception as error:  # one unreadable file must not stop the run
            stats.failed += 1
            progress(f"  skipped {key}: {error}")
            continue
        rows = []
        for chunk in chunks:
            text = embedding_text(chunk.kind, chunk.name, path.name,
                                  chunk.summary, chunk.text)
            rows.append({
                "kind": chunk.kind,
                "name": chunk.name,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "summary": chunk.summary,
                "text": chunk.text,
                "embed_hash": hashlib.sha1(text.encode("utf-8")).hexdigest(),
            })
        store.replace_file(key, root, info.st_mtime_ns, info.st_size, rows)
        stats.updated += 1
        if stats.updated % 200 == 0:
            store.db.commit()
            progress(f"  read {stats.updated} changed files...")

    # A configured folder that is temporarily unreachable (unplugged drive,
    # offline share) keeps its entries instead of being wiped from the index.
    offline = [str(r) for r in config.all_roots() if not r.is_dir()]
    for key in known.keys() - present:
        if any(key.startswith(root + os.sep) for root in offline):
            continue
        store.remove_file(key)
        stats.removed += 1
    store.db.commit()

    stats.embedded = embed_pending(config, store, get_embedder, progress)
    if stats.removed:
        store.prune_vectors()
    store.set_meta("last_indexed", str(time.time()))
    store.db.commit()
    stats.seconds = time.time() - started
    return stats


def embed_pending(config: Config, store: Store,
                  get_embedder: Callable[[], Embedder],
                  progress: Callable[[str], None]) -> int:
    pending = store.hashes_without_vectors(config.model)
    if not pending:
        return 0
    embedder = get_embedder()
    progress(f"  embedding {len(pending)} new chunks...")
    done = 0
    for i in range(0, len(pending), EMBED_BATCH):
        batch = pending[i : i + EMBED_BATCH]
        rows = store.chunks_for_hashes(batch)
        hashes = [h for h in batch if h in rows]
        texts = [
            embedding_text(r["kind"], r["name"], os.path.basename(r["path"]),
                           r["summary"], r["text"])
            for r in (rows[h] for h in hashes)
        ]
        store.save_vectors(hashes, config.model, embedder.embed(texts))
        store.db.commit()
        done += len(hashes)
        if done % (EMBED_BATCH * 10) == 0:
            progress(f"  embedded {done}/{len(pending)}")
    return done
