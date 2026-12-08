"""Embedding backends. All of them run locally; nothing leaves the machine."""

from __future__ import annotations

import os
import re
import sys
import zlib
from pathlib import Path
from typing import Protocol

import numpy as np

MAX_EMBED_CHARS = 1500


class Embedder(Protocol):
    name: str

    def embed(self, texts: list[str]) -> np.ndarray: ...


def _normalize(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (matrix / norms).astype(np.float32)


class FastEmbedder:
    """A small transformer run through ONNX on the CPU (via fastembed)."""

    def __init__(self, model: str, cache_dir: Path):
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        from fastembed import TextEmbedding

        cache_dir.mkdir(parents=True, exist_ok=True)
        if not any(cache_dir.iterdir()):
            print("Downloading the embedding model (first run only, a few "
                  "hundred MB)...", file=sys.stderr)
        self.name = model
        self._model = TextEmbedding(model_name=model, cache_dir=str(cache_dir))

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        vectors = list(self._model.embed(texts, batch_size=32))
        return _normalize(np.asarray(vectors, dtype=np.float32))


class HashEmbedder:
    """Dependency-free bag-of-words hashing. Used for tests and as a
    last-resort fallback; it matches shared words, not meaning."""

    DIM = 512
    name = "hash"

    def embed(self, texts: list[str]) -> np.ndarray:
        matrix = np.zeros((len(texts), self.DIM), dtype=np.float32)
        for row, text in enumerate(texts):
            for token in re.findall(r"[a-z0-9]+", text.lower()):
                h = zlib.crc32(token.encode())
                matrix[row, h % self.DIM] += 1.0 if (h >> 16) & 1 else -1.0
        return _normalize(matrix)


def load_embedder(model: str, cache_dir: Path) -> Embedder:
    if model == "hash":
        return HashEmbedder()
    return FastEmbedder(model, cache_dir)


def embedding_text(kind: str, name: str, filename: str, summary: str, text: str) -> str:
    """What the model actually sees for a chunk: the identifying context first,
    so that it survives truncation, then the content."""
    head = f"{name} ({kind}) in {filename}"
    if summary:
        head += f"\n{summary}"
    return f"{head}\n{text}"[:MAX_EMBED_CHARS]
