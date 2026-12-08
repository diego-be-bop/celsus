# Celsus

A local, searchable memory for your code, notebooks and notes, named after the
Library of Celsus at Ephesus.

Point it at your folders once. It splits every file along its natural
structure (functions, classes, notebook cells, note sections), indexes them by
exact words and by meaning, and takes you to the exact line when you search.
Everything runs on your machine and works offline; nothing is uploaded.

![The Celsus search window, Frost skin](docs/skins/frost.png)

```
> celsus search "dove avevo risolto il caricamento lento dei dati"

 1. data.py · lines 11-15  function  build_dataloader
    C:\projects\vision\src\data.py
       11 | def build_dataloader(dataset, batch_size=32, workers=8):
       12 |     """Create a DataLoader. pin_memory and persistent_workers fixed the
       13 |     slow epoch start we had on Windows."""

> celsus open 1        # opens VS Code at line 11
```

## Install

Requires Python 3.11+.

```bash
pip install -e .
```

Internet is needed twice: to install, and on the first indexing run, which
downloads the embedding model (about 220 MB, once) into `~/.celsus/models`.
After that Celsus works fully offline.

The search window uses [pywebview](https://pywebview.flowrl.com/), which draws
it with the system's web engine: WebView2 on Windows (built into Windows 11),
WebKit on macOS and Linux. Where that is missing, Celsus falls back to a plain
Tk window.

## Daily use

| Command | What it does |
| --- | --- |
| `celsus add <folder>` | Track a folder and index it |
| `celsus search "<query>"` (or `celsus s`) | Find something; queries can be in Italian or English |
| `celsus open <n>` (or `celsus o`) | Open result *n* of the last search at its line |
| `celsus window` (or `celsus w`) | Open the search window; see below |
| `celsus i` | Interactive mode: the model stays loaded, so each search is instant |
| `celsus note "<text>"` | Save a quick note into your memory |
| `celsus watch` | Keep the index up to date (rescans every 60 s) |
| `celsus index` | Update the index once, now |
| `celsus status` | Show tracked folders and index size |
| `celsus remove <folder>` | Stop tracking a folder |

Useful search options:

- `-k function` restricts to one kind: `function`, `method`, `class`, `module`,
  `cell`, `section`, `block`
- `-p vision` keeps only results whose path contains that text
- `-o` opens the top result straight away
- `--keyword` skips the model: exact words only, answers in under a second
- `--json` prints machine-readable results (for scripts or an AI assistant)

## The search window

```bash
celsus window
```

This starts one background process that keeps the model loaded (searches are
instant), keeps the index up to date, and listens for a global shortcut that
shows or hides the window from anywhere.

- **Shortcut.** With `hotkey = "auto"` (the default) Celsus tries
  `Ctrl+Alt+Space`, `Ctrl+Alt+K`, `Ctrl+Alt+M`, `Alt+Shift+Space` and
  `Ctrl+Alt+F12` in that order and keeps the first one Windows reports as free.
  The one in use is shown at the bottom of the window. To choose your own, set
  for example `hotkey = "ctrl+alt+j"` in the config.
- **Search as you type.** Up/Down move through the results; the right-hand
  pane shows the whole function, cell or section.
- **Recent searches.** With the search box empty, the list shows your last
  five searches (from the window and from `celsus search`); Enter runs one
  again.
- **Enter** opens the selected result in your editor at its line.
- **Ctrl+E edits the result in place.** The pane becomes a plain editor for
  just those lines; **Ctrl+S** writes them back to the file, **Esc** discards.
  It is meant for quick fixes, so it keeps no drafts and no history.
- **Esc** hides the window; **Ctrl+Q** quits the background process.
- **Ctrl+T** (or the *skin* button) switches skin and remembers the choice.

How in-place saving stays safe: it replaces only the lines shown, keeps the
file's encoding and line endings, writes atomically, and refuses to save if the
file changed on disk since it was indexed or while you were editing. Notebook
cells are read-only in the window.

Options: `--hidden` starts without showing the window, `--no-watch` leaves
index updates to a separate `celsus watch`, `--interval N` sets the rescan
period in seconds, `--theme NAME` picks a skin for this run, `--classic` uses
the plain Tk window.

### Skins

| Frost | Player |
| --- | --- |
| ![Frost](docs/skins/frost.png) | ![Player](docs/skins/player.png) |
| Ice and chrome: gel buttons, an iridescent disc, sparkles | A late-90s media player: metal frame, blue LCD, scrolling status |
| **Desktop** | **Cyber** |
| ![Desktop](docs/skins/desktop.png) | ![Cyber](docs/skins/cyber.png) |
| A system window from the turn of the millennium | Near-black, cyan lines, amber highlights |

A skin is one CSS file in `src/celsus/ui/web/themes/`. To make your own, copy
one, change it, and add its name to `THEMES` in `src/celsus/ui/backend.py`.
The bundled fonts (VT323, Silkscreen, Michroma, Varela Round, JetBrains Mono)
are under the SIL Open Font License; their licences are in
`src/celsus/ui/web/fonts/licenses/`.

## What gets indexed

| File type | Split into |
| --- | --- |
| `.py` | One chunk per function, method and class, plus module-level code |
| `.ipynb` | One chunk per cell, including its text output and nearest heading |
| `.md`, `.qmd`, `.rmd` | One chunk per heading section |
| `.txt`, `.rst`, `.sql`, `.r`, `.js`, `.sh`, ... | Blocks of about 60 lines |

Never read, whatever the settings: `.env` files, keys and certificates, files
named `*secret*` or `*credential*`, virtual environments, `.git`,
`node_modules`, caches and checkpoints. Files over 2 MB (notebooks: 30 MB) are
skipped.

## Keeping it up to date automatically

`celsus watch` only re-reads files whose size or modification time changed, and
only re-embeds the functions that actually changed, so an idle scan costs
almost nothing. The search window does the same job while it is running, so
you only need `celsus watch` if you do not use the window.

To start the window (hidden, waiting for its shortcut) at every Windows logon,
without a console:

```bash
schtasks /Create /TN celsus /SC ONLOGON /TR "pythonw -m celsus.cli window --hidden"
```

## Configuration

Settings live in `~/.celsus/config.toml` (created by the first `celsus add`):

- `roots`: tracked folders
- `exclude_dirs`, `exclude_files`: glob patterns to skip
- `editor`: command used by `open`; default `code -g {path}:{line}`
- `hotkey`: `"auto"`, or a combination such as `"ctrl+alt+k"`
- `theme`: `frost` (default), `player`, `desktop` or `cyber`
- `model`: embedding model; changing it re-embeds everything on the next index
- `max_file_mb`, `max_notebook_mb`: size limits

Set the `CELSUS_HOME` environment variable to keep everything somewhere other
than `~/.celsus`.

## How ranking works

Each result's score is its semantic similarity to the query, plus a keyword
bonus scaled by how many of the query's words the chunk contains (typing an
exact identifier is decisive; sharing one common word is nearly ignored), plus
a small bonus for things you have opened from earlier searches.

## Known limits

- A cold `celsus search` takes about 5 seconds, almost all of it loading the
  model. The search window avoids this by keeping the model loaded; in the
  terminal, use `celsus i` for a session of searches or `--keyword` for speed.
- The global shortcut is Windows-only, and "free" means no other program has
  registered it system-wide; a shortcut that only works inside one application
  is not detected.
- The default model is small. It handles Italian questions over English code
  well when the code has docstrings or descriptive names; it can miss loose
  paraphrases of terse, undocumented code.
- The skinned window has a fixed size; drag it by its title area. It uses
  about 100 MB more memory than the classic window, for the web engine.
- Notebooks open at the file, not at the cell: VS Code has no command-line
  switch for that. The result tells you the cell number.
- Vectors are compared by brute force, which is fast up to roughly 100,000
  chunks.

## Development

```bash
pip install -e ".[dev]"
```

```bash
pytest
```

The tests use a dependency-free hashing embedder (`model = "hash"`), so they
run offline in about a second.

## License

MIT, see [LICENSE](LICENSE). Bundled fonts keep their own SIL Open Font License.
