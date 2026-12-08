"""The search window: summoned by a global shortcut, it searches as you type,
shows your recent searches, and lets you fix a result in place.

One process does everything: it keeps the model loaded (so searches are
instant) and, unless told otherwise, keeps the index up to date as well.
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

from . import config as cfg
from . import edit, history, hotkey
from .embed import Embedder, load_embedder
from .indexer import run_index
from .search import Result, VectorCache, search
from .store import Store

# Palette: near-black navy, cyan line work, amber for whatever is active.
BG, PANEL, FIELD = "#0b0d16", "#0f1320", "#111827"
FG, CYAN, DIM, LINE = "#d6f5f7", "#56d7e2", "#4d8791", "#2a6c77"
AMBER, INK, RED = "#f2b233", "#14100a", "#d2463f"
GLOW = "#521419"             # top of the banner gradient
EDIT_BG, WARN, OK = "#191406", AMBER, "#7ee0b0"
TEXT_SELECT, DISABLED = "#1d4850", "#27474e"
RESULT_LIMIT = 12
DEBOUNCE_MS = 180

# First installed family wins; the last entry of each list ships with Windows.
TITLE_FONTS = ["Bahnschrift SemiBold", "Bahnschrift", "Segoe UI Semibold", "Segoe UI"]
LABEL_FONTS = ["Bahnschrift SemiCondensed", "Bahnschrift", "Segoe UI"]
BODY_FONTS = ["Bahnschrift", "Segoe UI"]
MONO_FONTS = ["Cascadia Mono", "Cascadia Code", "Consolas", "Courier New"]

HELP = "ENTER  OPEN IN EDITOR     CTRL+E  EDIT HERE     ESC  HIDE     CTRL+Q  QUIT"
HELP_EDIT = "EDITING     CTRL+S  SAVE TO FILE     ESC  DISCARD CHANGES"


class SearchWindow:
    def __init__(self, config: cfg.Config, store: Store, *, watch: bool = True,
                 interval: int = 60, open_result=None):
        self.config = config
        self.store = store
        self.watch = watch
        self.interval = interval
        self.open_result = open_result
        self.embedder: Embedder | None = None
        self.cache = VectorCache()
        self.items: list[tuple[str, object]] = []   # ("result", Result) | ("recent", str)
        self.region: edit.Region | None = None       # set while editing
        self.tasks: queue.Queue = queue.Queue()      # callables for the UI thread
        self._embedder_lock = threading.Lock()
        self._index_lock = threading.Lock()
        self._pending_search = None
        self._closing = False

        self._build()
        self.listener = hotkey.HotkeyListener(self._hotkey_candidates(),
                                              lambda: self.tasks.put(self.toggle))
        self.listener.start()
        self.listener.ready.wait(2)
        self.hotkey_label = (hotkey.pretty(self.listener.active)
                             if self.listener.active else None)
        self._set_status()
        threading.Thread(target=self._load_model, daemon=True).start()
        if watch:
            threading.Thread(target=self._watch_loop, daemon=True).start()
        self.root.after(60, self._pump)
        self._show_recent()

    # -- construction -------------------------------------------------------- #

    def _hotkey_candidates(self) -> list[str]:
        wanted = (self.config.hotkey or "auto").strip().lower()
        return hotkey.CANDIDATES if wanted == "auto" else [wanted]

    def _build(self) -> None:
        if sys.platform == "win32":
            try:  # crisp text on high-DPI screens
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass
        self.root = root = tk.Tk()
        root.withdraw()
        root.title("Celsus")
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.hide)
        scale = root.winfo_fpixels("1i") / 96
        width, height = int(1000 * scale), int(650 * scale)
        x = (root.winfo_screenwidth() - width) // 2
        y = max((root.winfo_screenheight() - height) // 3, 0)
        root.geometry(f"{width}x{height}+{x}+{y}")
        root.minsize(int(640 * scale), int(360 * scale))

        installed = set(tkfont.families(root))
        pick = lambda names: next((n for n in names if n in installed), names[-1])
        title, label = pick(TITLE_FONTS), pick(LABEL_FONTS)
        ui, mono = (pick(BODY_FONTS), 10), (pick(MONO_FONTS), 9)
        small = (label, 9)
        pad = int(14 * scale)

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Celsus.Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=FG, borderwidth=0, font=ui,
                        rowheight=int(28 * scale))
        style.map("Celsus.Treeview", background=[("selected", AMBER)],
                  foreground=[("selected", INK)])
        style.layout("Celsus.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("Celsus.TButton", background=PANEL, foreground=CYAN,
                        bordercolor=LINE, lightcolor=PANEL, darkcolor=PANEL,
                        borderwidth=1, focusthickness=0, relief="flat",
                        padding=(12, 3), font=small)
        style.map("Celsus.TButton",
                  background=[("disabled", PANEL), ("active", AMBER)],
                  foreground=[("disabled", DISABLED), ("active", INK)],
                  bordercolor=[("disabled", DISABLED), ("active", AMBER)])
        style.configure("Celsus.Vertical.TScrollbar", background=LINE,
                        troughcolor=PANEL, bordercolor=PANEL, darkcolor=LINE,
                        lightcolor=LINE, arrowcolor=CYAN, relief="flat")
        style.map("Celsus.Vertical.TScrollbar", background=[("active", CYAN)])

        # Banner: a red glow fading into the background, the name, and the
        # shortcut on the right (filled in once it is known).
        banner_h = int(58 * scale)
        self.banner = banner = tk.Canvas(root, height=banner_h, bg=BG,
                                         highlightthickness=0)
        banner.pack(fill="x")
        top = [int(GLOW[i : i + 2], 16) for i in (1, 3, 5)]
        bottom = [int(BG[i : i + 2], 16) for i in (1, 3, 5)]
        for row in range(banner_h):
            mix = (row / banner_h) ** 0.8
            shade = "#%02x%02x%02x" % tuple(
                round(a + (b - a) * mix) for a, b in zip(top, bottom))
            banner.create_line(0, row, 6000, row, fill=shade)
        title_font = tkfont.Font(root, family=title, size=19, weight="bold")
        middle = banner_h // 2
        banner.create_text(pad, middle, text="CELSUS", anchor="w", fill="#ffffff",
                           font=title_font)
        banner.create_text(pad + title_font.measure("CELSUS") + int(12 * scale),
                           middle + int(3 * scale), text="MEMORY SEARCH",
                           anchor="w", fill=CYAN, font=(label, 11))
        self._badge = banner.create_text(0, middle, anchor="e", fill=AMBER,
                                         font=(label, 10), text="")
        banner.create_line(pad, banner_h - 1, 6000, banner_h - 1, fill=RED)
        banner.create_line(pad, banner_h - 2, pad + int(72 * scale), banner_h - 2,
                           fill=CYAN, width=2)
        banner.bind("<Configure>", lambda event: banner.coords(
            self._badge, event.width - pad, middle))

        self.query = tk.StringVar()
        box = tk.Frame(root, bg=FIELD, highlightthickness=1,
                       highlightbackground=LINE, highlightcolor=CYAN)
        box.pack(fill="x", padx=pad, pady=(pad, pad // 2))
        tk.Label(box, text=">", bg=FIELD, fg=AMBER, font=(title, 15)).pack(
            side="left", padx=(pad, 0))
        self.entry = tk.Entry(box, textvariable=self.query, font=(ui[0], 15),
                              bg=FIELD, fg=FG, insertbackground=AMBER, relief="flat",
                              selectbackground=TEXT_SELECT, selectforeground=FG,
                              disabledbackground=FIELD, disabledforeground=DIM)
        self.entry.pack(fill="x", padx=(pad // 2, pad), ipady=int(7 * scale))

        self.status = tk.Label(root, bg=BG, fg=DIM, font=small, anchor="w")
        self.status.pack(side="bottom", fill="x", padx=pad, pady=(4, pad // 2))

        body = tk.PanedWindow(root, orient="horizontal", bg=BG, sashwidth=pad // 2,
                              bd=0, relief="flat")
        body.pack(fill="both", expand=True, padx=pad)

        left = tk.Frame(body, bg=PANEL, highlightthickness=1,
                        highlightbackground=LINE)
        self.list_title = tk.Label(left, bg=PANEL, fg=CYAN, font=small,
                                   anchor="w", padx=10, pady=6)
        self.list_title.pack(fill="x")
        tk.Frame(left, bg=LINE, height=1).pack(fill="x")
        self.tree = ttk.Treeview(left, style="Celsus.Treeview", show="",
                                 columns=("name", "where"), selectmode="browse")
        self.tree.column("name", stretch=True, width=int(230 * scale))
        self.tree.column("where", stretch=False, width=int(150 * scale), anchor="e")
        self.tree.tag_configure("recent", foreground=CYAN)
        self.tree.pack(fill="both", expand=True, padx=1, pady=(0, 1))
        body.add(left, width=int(400 * scale), minsize=int(220 * scale))

        self.right = right = tk.Frame(body, bg=PANEL, highlightthickness=1,
                                      highlightbackground=LINE)
        bar = tk.Frame(right, bg=PANEL)
        bar.pack(fill="x")
        self.save_button = ttk.Button(bar, text="SAVE", style="Celsus.TButton",
                                      command=self.save_edit, state="disabled")
        self.save_button.pack(side="right", padx=(4, 8), pady=5)
        self.edit_button = ttk.Button(bar, text="EDIT HERE", style="Celsus.TButton",
                                      command=self.begin_edit, state="disabled")
        self.edit_button.pack(side="right", pady=5)
        self.open_button = ttk.Button(bar, text="OPEN IN EDITOR",
                                      style="Celsus.TButton",
                                      command=self.open_selected, state="disabled")
        self.open_button.pack(side="right", padx=4, pady=5)
        self.header = tk.Label(bar, bg=PANEL, fg=DIM, font=small, anchor="w",
                               padx=10)
        self.header.pack(side="left", fill="x", expand=True)
        tk.Frame(right, bg=LINE, height=1).pack(fill="x")
        scroll = ttk.Scrollbar(right, style="Celsus.Vertical.TScrollbar")
        scroll.pack(side="right", fill="y")
        self.text = tk.Text(right, font=mono, bg=PANEL, fg=FG, insertbackground=AMBER,
                            selectbackground=TEXT_SELECT, selectforeground=FG,
                            relief="flat", wrap="none", undo=True, padx=12, pady=10,
                            yscrollcommand=scroll.set, state="disabled")
        self.text.pack(fill="both", expand=True)
        scroll.config(command=self.text.yview)
        body.add(right, minsize=int(260 * scale))

        self.query.trace_add("write", lambda *_: self._schedule_search())
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._on_select())
        self.tree.bind("<Double-1>", lambda _e: self.activate())
        self.tree.bind("<Return>", lambda _e: self.activate())
        self.entry.bind("<Return>", lambda _e: self.activate())
        self.entry.bind("<Down>", lambda _e: self._move(1))
        self.entry.bind("<Up>", lambda _e: self._move(-1))
        root.bind("<Escape>", lambda _e: self.escape())
        root.bind("<Control-e>", lambda _e: self.begin_edit())
        root.bind("<Control-s>", lambda _e: self.save_edit())
        root.bind("<Control-q>", lambda _e: self.quit())
        self.text.bind("<Tab>", self._indent)

    # -- background work ----------------------------------------------------- #

    def _get_embedder(self) -> Embedder:
        with self._embedder_lock:
            if self.embedder is None:
                self.embedder = load_embedder(self.config.model, self.config.model_dir)
            return self.embedder

    def _load_model(self) -> None:
        try:
            self._get_embedder()
            self.tasks.put(lambda: (self._set_status(), self._refresh()))
        except Exception as error:
            message = f"Semantic search unavailable ({error}); matching words only."
            self.tasks.put(lambda: self._set_status(message, WARN))

    def _reindex(self) -> bool:
        """Runs in a worker thread, with its own database connection."""
        with self._index_lock:
            store = Store(self.config.db_path)
            try:
                self.config = cfg.load()
                return run_index(self.config, store, self._get_embedder).changed
            finally:
                store.close()

    def _reindex_async(self) -> None:
        def work():
            try:
                self._reindex()
            finally:
                self.tasks.put(self._refresh)
        threading.Thread(target=work, daemon=True).start()

    def _watch_loop(self) -> None:
        while not self._closing:
            try:
                if self._reindex():
                    self.tasks.put(self._refresh)
            except Exception:
                pass  # e.g. a file locked mid-write; the next pass retries
            time.sleep(self.interval)

    def _pump(self) -> None:
        """Run whatever the worker threads asked the UI thread to do."""
        try:
            while True:
                self.tasks.get_nowait()()
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(60, self._pump)

    # -- visibility ---------------------------------------------------------- #

    def show(self) -> None:
        self.root.deiconify()
        self.root.attributes("-topmost", True)
        self.root.lift()
        self.root.focus_force()
        if self.region is None:
            self.entry.focus_set()
            self.entry.select_range(0, "end")
            if not self.query.get().strip():
                self._show_recent()

    def hide(self) -> None:
        if self.region is not None:
            self.cancel_edit()
        self._remember()
        self.root.withdraw()

    def toggle(self) -> None:
        if self.root.state() == "withdrawn":
            self.show()
        else:
            self.hide()

    def escape(self) -> None:
        if self.region is not None:
            self.cancel_edit()
        else:
            self.hide()

    def quit(self) -> None:
        self._closing = True
        self._remember()
        self.listener.stop()
        self.root.destroy()

    # -- searching ----------------------------------------------------------- #

    def _schedule_search(self) -> None:
        if self._pending_search is not None:
            self.root.after_cancel(self._pending_search)
        self._pending_search = self.root.after(DEBOUNCE_MS, self._refresh)

    def _refresh(self) -> None:
        """Re-run the current query (or show recents). Never while editing."""
        self._pending_search = None
        if self.region is not None:
            return
        text = self.query.get().strip()
        if not text:
            self._show_recent()
            return
        results = search(self.store, self.embedder, text, limit=RESULT_LIMIT,
                         cache=self.cache)
        self.items = [("result", r) for r in results]
        self.list_title.config(
            text=f"{len(results)} RESULTS" if results else "NO MATCHES")
        self._fill()

    def _show_recent(self) -> None:
        queries = history.recent(5)
        self.items = [("recent", q) for q in queries]
        self.list_title.config(
            text="RECENT SEARCHES" if queries else "TYPE TO SEARCH YOUR MEMORY")
        self._fill()

    def _fill(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, (kind, item) in enumerate(self.items):
            if kind == "recent":
                self.tree.insert("", "end", iid=str(index), values=(item, ""),
                                 tags=("recent",))
            else:
                where = f"{os.path.basename(item.path)}:{item.start_line}"
                if item.kind == "cell":
                    where = f"{os.path.basename(item.path)} #{item.start_line}"
                self.tree.insert("", "end", iid=str(index),
                                 values=(f"{item.name}", where))
        if self.items:
            self.tree.selection_set("0")
        else:
            self._on_select()

    def _selected(self) -> tuple[str, object] | None:
        selection = self.tree.selection()
        if not selection:
            return None
        return self.items[int(selection[0])]

    def _move(self, step: int) -> str:
        if self.items:
            selection = self.tree.selection()
            current = int(selection[0]) if selection else -1
            target = str(min(max(current + step, 0), len(self.items) - 1))
            self.tree.selection_set(target)
            self.tree.see(target)
        return "break"

    def _on_select(self) -> None:
        if self.region is not None:
            return
        picked = self._selected()
        is_result = picked is not None and picked[0] == "result"
        self.open_button.config(state="normal" if is_result else "disabled")
        self.edit_button.config(state="normal" if is_result else "disabled")
        if picked is None:
            self._show_text("", "")
        elif picked[0] == "recent":
            self._show_text("", "PRESS ENTER TO RUN THIS SEARCH AGAIN")
        else:
            result: Result = picked[1]
            self._show_text(result.text, self._describe(result.path, result.location,
                                                        result.kind))

    @staticmethod
    def _describe(path: str, location: str, prefix: str) -> str:
        """File name and lines first: the folder may be cut off if it is long."""
        return (f"{prefix.upper()}  ·  {os.path.basename(path)}  ·  {location}"
                f"     {os.path.dirname(path)}")

    def _show_text(self, body: str, header: str) -> None:
        self.header.config(text=header, fg=DIM)
        self.text.config(state="normal", bg=PANEL)
        self.right.config(highlightbackground=LINE)
        self.text.delete("1.0", "end")
        self.text.insert("1.0", body)
        self.text.edit_reset()
        self.text.config(state="disabled")

    def _remember(self) -> None:
        if self.items and self.items[0][0] == "result":
            history.add(self.query.get())

    # -- acting on a result -------------------------------------------------- #

    def activate(self) -> str:
        """Enter / double-click: re-run a recent search, or open a result."""
        picked = self._selected()
        if picked is None:
            return "break"
        if picked[0] == "recent":
            self.query.set(picked[1])
            self.entry.icursor("end")
            self._refresh()
        else:
            self.open_selected()
        return "break"

    def open_selected(self) -> None:
        picked = self._selected()
        if picked is None or picked[0] != "result":
            return
        self._remember()
        if self.open_result is not None:
            self.open_result(picked[1].to_dict())
        self.root.withdraw()

    def begin_edit(self) -> str:
        picked = self._selected()
        if self.region is not None or picked is None or picked[0] != "result":
            return "break"
        result: Result = picked[1]
        try:
            region = edit.load_region(result.path, result.start_line, result.end_line,
                                      indexed=self.store.file_signature(result.path))
        except edit.EditError as error:
            self._set_status(str(error), WARN)
            if "index" in str(error).lower():
                self._reindex_async()
            return "break"
        self._remember()
        self.region = region
        self.header.config(
            text=self._describe(region.path, f"lines {region.start_line}-"
                                             f"{region.end_line}", "EDITING"),
            fg=WARN)
        self.text.config(state="normal", bg=EDIT_BG)
        self.right.config(highlightbackground=AMBER)
        self.text.delete("1.0", "end")
        self.text.insert("1.0", region.text)
        self.text.edit_reset()
        self.text.mark_set("insert", "1.0")
        self.text.focus_set()
        self.entry.config(state="disabled")
        self.edit_button.config(state="disabled")
        self.open_button.config(state="disabled")
        self.save_button.config(state="normal")
        self._set_status(HELP_EDIT, WARN)
        return "break"

    def save_edit(self) -> str:
        if self.region is None:
            return "break"
        new_text = self.text.get("1.0", "end-1c")
        try:
            saved = edit.save_region(self.region, new_text)
        except edit.EditError as error:
            self._set_status(str(error), WARN)
            return "break"
        name = os.path.basename(saved.path)
        self._leave_edit()
        self._show_text(new_text, self._describe(
            saved.path, f"lines {saved.start_line}-{saved.end_line}", "saved"))
        self._set_status(f"Saved {name} (lines {saved.start_line}-{saved.end_line}). "
                         "Updating the index...", OK)
        self._reindex_async()   # line numbers below the edit have moved
        return "break"

    def cancel_edit(self) -> None:
        self._leave_edit()
        self._on_select()
        self._set_status()

    def _leave_edit(self) -> None:
        self.region = None
        self.entry.config(state="normal")
        self.save_button.config(state="disabled")
        self.entry.focus_set()

    def _indent(self, _event) -> str:
        self.text.insert("insert", "    ")
        return "break"

    # -- status -------------------------------------------------------------- #

    def _set_status(self, message: str | None = None, color: str = DIM) -> None:
        shortcut = getattr(self, "hotkey_label", None)
        if shortcut:
            self.banner.itemconfigure(self._badge,
                                      text=f"{shortcut.upper()}  SHOW / HIDE")
        if message is None:
            parts = [HELP]
            if self.embedder is None:
                parts.append("LOADING MODEL...")
            message = "     ".join(parts)
        self.status.config(text=message, fg=color)

    def run(self, start_hidden: bool = False) -> None:
        if not start_hidden:
            self.show()
        self.root.mainloop()


from .hotkey import already_running  # noqa: E402,F401  (kept for imports)
