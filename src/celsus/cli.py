"""Command line interface for celsus."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, config as cfg, history
from .embed import Embedder, load_embedder
from .indexer import run_index
from .search import Result, search
from .store import Store

BOLD, DIM, CYAN, YELLOW, RESET = "\033[1m", "\033[2m", "\033[36m", "\033[33m", "\033[0m"


def _color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def paint(text: str, code: str) -> str:
    return f"{code}{text}{RESET}" if _color() else text


class App:
    """Shared state for one invocation; loads the model at most once."""

    def __init__(self) -> None:
        self.config = cfg.load()
        self.store = Store(self.config.db_path)
        self._embedder: Embedder | None = None
        self._embedder_failed = False

    def embedder(self) -> Embedder:
        if self._embedder is None:
            self._embedder = load_embedder(self.config.model, self.config.model_dir)
        return self._embedder

    def embedder_or_none(self) -> Embedder | None:
        """For searching: degrade to keyword-only rather than fail."""
        if self._embedder_failed:
            return None
        try:
            return self.embedder()
        except Exception as error:
            self._embedder_failed = True
            print(f"(semantic search unavailable: {error}; using keywords only)",
                  file=sys.stderr)
            return None

    @property
    def last_search_path(self) -> Path:
        return cfg.home() / "last_search.json"


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #

def print_results(results: list[Result]) -> None:
    if not results:
        print("No matches. Try other words, or run `celsus status` to check "
              "what is indexed.")
        return
    for r in results:
        filename = os.path.basename(r.path)
        title = f"{filename} · {r.location}"
        print(f"{paint(f'{r.rank:>2}.', BOLD)} {paint(title, CYAN)}  "
              f"{paint(r.kind, DIM)}  {paint(r.name, BOLD)}")
        print(f"    {paint(r.path, DIM)}")
        for number, line in r.preview:
            print(f"    {paint(f'{number:>5} |', DIM)} {line}")
        print()


def save_last(app: App, results: list[Result]) -> None:
    app.last_search_path.write_text(
        json.dumps([r.to_dict() for r in results]), encoding="utf-8"
    )


def open_result(app: App, entry: dict) -> None:
    path, kind = entry["path"], entry["kind"]
    line = 1 if kind == "cell" else entry["start_line"]
    app.store.record_open(path, entry["name"])
    command = [
        part.replace("{path}", path).replace("{line}", str(line))
        for part in shlex.split(app.config.editor, posix=False)
    ]
    executable = shutil.which(command[0])
    if executable:
        subprocess.run([executable, *command[1:]], check=False)
    elif hasattr(os, "startfile"):
        os.startfile(path)  # editor not found: fall back to the default app
    else:
        print(f"Editor '{command[0]}' not found. File: {path}:{line}")
        return
    where = f"cell {entry['start_line']}" if kind == "cell" else f"line {line}"
    print(f"Opened {path} ({where})")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_add(app: App, args) -> int:
    for folder in args.folders:
        root = cfg.normalize_root(folder)
        if not os.path.isdir(root):
            print(f"Not a folder: {root}")
            return 1
        if root not in app.config.roots:
            app.config.roots.append(root)
            print(f"Added {root}")
        else:
            print(f"Already tracked: {root}")
    app.config.save()
    return 0 if args.no_index else cmd_index(app, args)


def cmd_remove(app: App, args) -> int:
    root = cfg.normalize_root(args.folder)
    if root not in app.config.roots:
        print(f"Not tracked: {root}")
        return 1
    app.config.roots.remove(root)
    app.config.save()
    stats = run_index(app.config, app.store, app.embedder)
    print(f"Removed {root} ({stats.removed} files dropped from the index)")
    return 0


def cmd_index(app: App, args) -> int:
    if not app.config.all_roots():
        print("Nothing to index yet. Start with: celsus add <folder>")
        return 1
    print("Indexing...")
    stats = run_index(app.config, app.store, app.embedder,
                      full=getattr(args, "full", False), progress=print)
    print(f"Done in {stats.seconds:.1f}s: {stats.scanned} files scanned, "
          f"{stats.updated} updated, {stats.removed} removed, "
          f"{stats.embedded} chunks embedded"
          + (f", {stats.failed} skipped" if stats.failed else ""))
    return 0


def cmd_watch(app: App, args) -> int:
    print(f"Watching {len(app.config.all_roots())} folder(s) every "
          f"{args.interval}s. Ctrl+C to stop.")
    try:
        while True:
            app.config = cfg.load()  # pick up folders added meanwhile
            stats = run_index(app.config, app.store, app.embedder)
            if stats.changed:
                stamp = dt.datetime.now().strftime("%H:%M:%S")
                print(f"[{stamp}] {stats.updated} updated, {stats.removed} removed, "
                      f"{stats.embedded} embedded ({stats.seconds:.1f}s)", flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def cmd_search(app: App, args) -> int:
    query = " ".join(args.query)
    embedder = None if args.keyword else app.embedder_or_none()
    results = search(app.store, embedder, query, limit=args.limit,
                     kind=args.kind, path_contains=args.path)
    save_last(app, results)
    if results:
        history.add(query)
    if args.json:
        print(json.dumps([r.to_dict() for r in results], indent=2, ensure_ascii=False))
    else:
        print_results(results)
    if args.open and results:
        open_result(app, results[0].to_dict())
    return 0 if results else 1


def cmd_open(app: App, args) -> int:
    if not app.last_search_path.exists():
        print("No previous search. Run: celsus search \"...\"")
        return 1
    entries = json.loads(app.last_search_path.read_text(encoding="utf-8"))
    if not 1 <= args.number <= len(entries):
        print(f"Pick a number between 1 and {len(entries)}.")
        return 1
    open_result(app, entries[args.number - 1])
    return 0


def cmd_interactive(app: App, args) -> int:
    print("celsus interactive. Type a query, a result number to open it, "
          "or `q` to quit.")
    app.embedder_or_none()  # load the model once, up front
    results: list[Result] = []
    while True:
        try:
            line = input(paint("celsus> ", BOLD)).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line.lower() in ("q", "quit", "exit"):
            return 0
        if line.isdigit():
            number = int(line)
            if 1 <= number <= len(results):
                open_result(app, results[number - 1].to_dict())
            else:
                print("No result with that number.")
            continue
        results = search(app.store, app.embedder_or_none(), line, limit=args.limit)
        save_last(app, results)
        print_results(results)


def cmd_window(app: App, args) -> int:
    from .hotkey import already_running

    if already_running():
        print("The Celsus window is already running. Press its shortcut to show it.")
        return 0
    if not args.classic:
        try:
            from .ui.app import run as run_web
        except ImportError as error:
            print(f"The skinned window is unavailable ({error}); "
                  "using the classic window.")
        else:
            app.store.close()  # the window opens its own connections
            try:
                run_web(app.config, hidden=args.hidden, watch=not args.no_watch,
                        interval=args.interval, theme=args.theme)
                return 0
            except Exception as error:
                print(f"The skinned window could not start ({error}); "
                      "using the classic window.")
            finally:
                app.store = Store(app.config.db_path)
    return run_classic_window(app, args)


def run_classic_window(app: App, args) -> int:
    try:
        from .window import SearchWindow
    except ImportError as error:
        print(f"The classic window needs Tk, which this Python lacks: {error}")
        return 1
    window = SearchWindow(
        app.config, app.store, watch=not args.no_watch, interval=args.interval,
        open_result=lambda entry: open_result(app, entry),
    )
    shortcut = window.hotkey_label or "none available (set `hotkey` in the config)"
    print(f"Celsus window running. Shortcut to show or hide it: {shortcut}")
    window.run(start_hidden=args.hidden)
    return 0


def cmd_note(app: App, args) -> int:
    text = " ".join(args.text).strip()
    if not text and not sys.stdin.isatty():
        text = sys.stdin.read().strip()
    if not text:
        print("Nothing to save. Usage: celsus note \"something worth remembering\"")
        return 1
    now = dt.datetime.now()
    app.config.notes_dir.mkdir(parents=True, exist_ok=True)
    target = app.config.notes_dir / f"{now:%Y-%m}.md"
    title = args.title or text.splitlines()[0][:70]
    with target.open("a", encoding="utf-8") as handle:
        handle.write(f"\n## {title} ({now:%Y-%m-%d %H:%M})\n\n{text}\n")
    run_index(app.config, app.store, app.embedder)
    print(f"Saved to {target}")
    return 0


def cmd_status(app: App, args) -> int:
    stats = app.store.stats()
    last = app.store.get_meta("last_indexed")
    print(f"celsus {__version__}")
    print(f"Home:    {cfg.home()}")
    print(f"Model:   {app.config.model}")
    print(f"Editor:  {app.config.editor}")
    print(f"Hotkey:  {app.config.hotkey}")
    print(f"Skin:    {app.config.theme}")
    print("Folders:")
    for root in app.config.all_roots() or ["(none; run `celsus add <folder>`)"]:
        missing = "" if os.path.isdir(str(root)) else "  [not reachable]"
        print(f"  {root}{missing}")
    kinds = ", ".join(f"{n} {k}" for k, n in stats["kinds"].items()) or "empty"
    print(f"Index:   {stats['files']} files, {stats['chunks']} chunks ({kinds})")
    if app.config.db_path.exists():
        print(f"Size:    {app.config.db_path.stat().st_size / 1e6:.1f} MB")
    if last:
        print(f"Updated: {dt.datetime.fromtimestamp(float(last)):%Y-%m-%d %H:%M:%S}")
    return 0


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="celsus",
        description="A local, searchable memory for your code, notebooks and notes.",
    )
    parser.add_argument("--version", action="version", version=f"celsus {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add", help="track a folder and index it")
    p.add_argument("folders", nargs="+")
    p.add_argument("--no-index", action="store_true", help="register only")
    p.set_defaults(run=cmd_add)

    p = sub.add_parser("remove", help="stop tracking a folder")
    p.add_argument("folder")
    p.set_defaults(run=cmd_remove)

    p = sub.add_parser("index", help="update the index now")
    p.add_argument("--full", action="store_true", help="re-read every file")
    p.set_defaults(run=cmd_index)

    p = sub.add_parser("watch", help="keep the index up to date in the background")
    p.add_argument("--interval", type=int, default=60, help="seconds between scans")
    p.set_defaults(run=cmd_watch)

    p = sub.add_parser("search", aliases=["s"], help="find something")
    p.add_argument("query", nargs="+")
    p.add_argument("-n", "--limit", type=int, default=6)
    p.add_argument("-k", "--kind", choices=[
        "function", "method", "class", "module", "cell", "section", "block"])
    p.add_argument("-p", "--path", help="only results whose path contains this")
    p.add_argument("-o", "--open", action="store_true", help="open the top result")
    p.add_argument("--keyword", action="store_true", help="exact words only (fast)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_search)

    p = sub.add_parser("open", aliases=["o"], help="open result N of the last search")
    p.add_argument("number", type=int)
    p.set_defaults(run=cmd_open)

    p = sub.add_parser("i", help="interactive mode (model stays loaded)")
    p.add_argument("-n", "--limit", type=int, default=6)
    p.set_defaults(run=cmd_interactive)

    p = sub.add_parser("window", aliases=["w"],
                       help="search window with a global shortcut")
    p.add_argument("--hidden", action="store_true",
                   help="start in the background; show it with the shortcut")
    p.add_argument("--no-watch", action="store_true",
                   help="do not keep the index up to date from this process")
    p.add_argument("--interval", type=int, default=60, help="seconds between scans")
    p.add_argument("--theme", choices=["frost", "player", "desktop", "cyber"],
                   help="skin for this run (Ctrl+T in the window changes it for good)")
    p.add_argument("--classic", action="store_true",
                   help="use the plain Tk window instead of the skinned one")
    p.set_defaults(run=cmd_window)

    p = sub.add_parser("note", help="save a quick note into your memory")
    p.add_argument("text", nargs="*")
    p.add_argument("-t", "--title")
    p.set_defaults(run=cmd_note)

    p = sub.add_parser("status", help="show what is indexed")
    p.set_defaults(run=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if os.name == "nt":
        os.system("")  # enable ANSI colors in the classic Windows console
    args = build_parser().parse_args(argv)
    app = App()
    try:
        return args.run(app, args)
    finally:
        app.store.close()


if __name__ == "__main__":
    sys.exit(main())
