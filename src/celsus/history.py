"""Recent searches, most recent first."""

from __future__ import annotations

import json

from . import config as cfg

KEEP = 50


def _path():
    return cfg.home() / "history.json"


def recent(count: int = 5) -> list[str]:
    try:
        entries = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in entries if isinstance(e, str)][:count]


def add(query: str) -> None:
    query = " ".join(query.split())
    if not query:
        return
    entries = [e for e in recent(KEEP) if e.lower() != query.lower()]
    cfg.home().mkdir(parents=True, exist_ok=True)
    _path().write_text(json.dumps([query, *entries][:KEEP], ensure_ascii=False),
                       encoding="utf-8")
