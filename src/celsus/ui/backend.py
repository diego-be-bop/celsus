"""Everything the web window asks Python for. No UI code lives here, so it can
be tested without opening a window."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import threading
import time
from typing import Callable

from .. import config as cfg
from .. import edit, history
from ..embed import Embedder, load_embedder
from ..indexer import run_index
from ..search import Result, VectorCache, query_terms, search
from ..store import Store

THEMES = ("frost", "player", "desktop", "cyber")
RESULT_LIMIT = 12


def describe(result: Result) -> dict:
    """A search result as the page needs it."""
    filename = os.path.basename(result.path)
    where = (f"{filename} #{result.start_line}" if result.kind == "cell"
             else f"{filename}:{result.start_line}")
    return {
        "path": result.path,
        "dir": os.path.dirname(result.path),
        "file": filename,
        "name": result.name,
        "kind": result.kind,
        "start_line": result.start_line,
        "end_line": result.end_line,
        "location": result.location,
        "where": where,
        "text": result.text,
    }


def launch_editor(command: str, path: str, line: int) -> None:
    parts = [p.replace("{path}", path).replace("{line}", str(line))
             for p in shlex.split(command, posix=False)]
    executable = shutil.which(parts[0])
    if executable:
        subprocess.Popen([executable, *parts[1:]])
    elif hasattr(os, "startfile"):
        os.startfile(path)  # editor not found: open with the default app


class Backend:
    def __init__(self, config: cfg.Config, *, watch: bool = True, interval: int = 60):
        self.config = config
        self.watch = watch
        self.interval = interval
        self.store = Store(config.db_path, threaded=True)
        self.lock = threading.RLock()            # guards self.store
        self.cache = VectorCache()
        self.embedder: Embedder | None = None
        self.embedder_error: str | None = None
        self.region: edit.Region | None = None
        self.hotkey: str | None = None
        self.closing = False
        # Set by the window: push an event to the page, hide, quit, theme hook.
        self.notify: Callable[[str], None] = lambda event: None
        self.on_hide: Callable[[], None] = lambda: None
        self.on_quit: Callable[[], None] = lambda: None
        self.on_theme: Callable[[str], None] = lambda name: None
        self._embedder_lock = threading.Lock()
        self._index_lock = threading.Lock()

    # -- background work ----------------------------------------------------- #

    def start(self) -> None:
        threading.Thread(target=self._load_model, daemon=True).start()
        if self.watch:
            threading.Thread(target=self._watch_loop, daemon=True).start()

    def _get_embedder(self) -> Embedder:
        with self._embedder_lock:
            if self.embedder is None:
                self.embedder = load_embedder(self.config.model, self.config.model_dir)
            return self.embedder

    def _load_model(self) -> None:
        try:
            self._get_embedder()
        except Exception as error:
            self.embedder_error = str(error)
        self.notify("status")

    def reindex(self) -> bool:
        with self._index_lock:
            store = Store(self.config.db_path)
            try:
                fresh = cfg.load()
                self.config.roots = fresh.roots
                return run_index(self.config, store, self._get_embedder).changed
            finally:
                store.close()

    def reindex_async(self) -> None:
        def work():
            try:
                self.reindex()
            except Exception:
                pass
            self.notify("index")
        threading.Thread(target=work, daemon=True).start()

    def _watch_loop(self) -> None:
        while not self.closing:
            try:
                if self.reindex():
                    self.notify("index")
            except Exception:
                pass  # e.g. a file locked mid-write; the next pass retries
            for _ in range(self.interval * 10):
                if self.closing:
                    return
                time.sleep(0.1)

    # -- what the page calls ------------------------------------------------- #

    def info(self) -> dict:
        if self.embedder is not None:
            model = "ready"
        elif self.embedder_error:
            model = "keywords only"
        else:
            model = "loading"
        theme = self.config.theme if self.config.theme in THEMES else THEMES[0]
        return {"theme": theme, "themes": list(THEMES), "hotkey": self.hotkey,
                "model": model, "model_error": self.embedder_error}

    def search(self, query: str) -> dict:
        query = " ".join(str(query).split())
        if not query:
            return {"items": [], "terms": []}
        with self.lock:
            results = search(self.store, self.embedder, query, limit=RESULT_LIMIT,
                             cache=self.cache)
        return {"items": [describe(r) for r in results], "terms": query_terms(query)}

    def recent(self) -> list[str]:
        return history.recent(5)

    def remember(self, query: str) -> None:
        history.add(str(query))

    def open(self, item: dict) -> None:
        path, kind = str(item["path"]), str(item["kind"])
        line = 1 if kind == "cell" else int(item["start_line"])
        with self.lock:
            self.store.record_open(path, str(item["name"]))
        launch_editor(self.config.editor, path, line)
        self.on_hide()

    def begin_edit(self, item: dict) -> dict:
        path = str(item["path"])
        try:
            with self.lock:
                indexed = self.store.file_signature(path)
            region = edit.load_region(path, int(item["start_line"]),
                                      int(item["end_line"]), indexed=indexed)
        except edit.EditError as error:
            if "index" in str(error).lower():
                self.reindex_async()
            return {"ok": False, "error": str(error)}
        self.region = region
        return {"ok": True, "text": region.text, "start": region.start_line,
                "end": region.end_line}

    def save_edit(self, text: str) -> dict:
        if self.region is None:
            return {"ok": False, "error": "Nothing is being edited."}
        try:
            saved = edit.save_region(self.region, str(text))
        except edit.EditError as error:
            return {"ok": False, "error": str(error)}
        self.region = None
        self.reindex_async()   # line numbers below the edit have moved
        return {"ok": True, "file": os.path.basename(saved.path),
                "start": saved.start_line, "end": saved.end_line}

    def cancel_edit(self) -> None:
        self.region = None

    def set_theme(self, name: str) -> str:
        if name not in THEMES:
            return self.info()["theme"]
        saved = cfg.load()
        saved.theme = name
        saved.save()
        self.config.theme = name
        self.on_theme(name)
        return name

    def hide(self) -> None:
        self.on_hide()

    def quit(self) -> None:
        self.closing = True
        self.on_quit()


class Api:
    """The only object the page can reach. pywebview exposes its public
    methods; the backend sits behind an underscore so it stays hidden."""

    def __init__(self, backend: Backend):
        self._b = backend

    def info(self): return self._b.info()
    def search(self, query): return self._b.search(query)
    def recent(self): return self._b.recent()
    def remember(self, query): return self._b.remember(query)
    def open(self, item): return self._b.open(item)
    def begin_edit(self, item): return self._b.begin_edit(item)
    def save_edit(self, text): return self._b.save_edit(text)
    def cancel_edit(self): return self._b.cancel_edit()
    def set_theme(self, name): return self._b.set_theme(name)
    def hide(self): return self._b.hide()
    def quit(self): return self._b.quit()
