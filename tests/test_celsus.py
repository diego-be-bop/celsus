import re
import json
import os
import textwrap

import pytest

from celsus import config as cfg
from celsus.embed import HashEmbedder
from celsus.extract import extract_markdown, extract_notebook, extract_python
from celsus.indexer import run_index
from celsus.search import fts_query, query_terms, search
from celsus.store import Store, split_identifiers

PY_SOURCE = textwrap.dedent('''\
    """Data utilities."""
    import os

    SEED = 42


    @cache
    def load_images(folder, size=224):
        """Read every image in a folder and resize it."""
        return [resize(p, size) for p in os.listdir(folder)]


    class ImageDataset:
        """A dataset of images on disk."""

        root = "data"

        def __init__(self, root):
            self.root = root

        def __getitem__(self, index):
            return load_images(self.root)[index]


    if __name__ == "__main__":
        print(load_images("."))
''')


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #

def test_python_chunks_follow_structure():
    chunks = {c.name: c for c in extract_python(PY_SOURCE)}
    assert set(chunks) == {
        "module-level code", "load_images", "ImageDataset",
        "ImageDataset.__init__", "ImageDataset.__getitem__",
    }

    func = chunks["load_images"]
    assert func.kind == "function"
    assert func.start_line == 7          # the decorator line, not the def
    assert func.text.startswith("@cache")
    assert func.summary == "Read every image in a folder and resize it."

    cls = chunks["ImageDataset"]
    assert cls.kind == "class"
    assert "def __init__" not in cls.text  # methods live in their own chunks
    assert "members: __init__, __getitem__" in cls.text

    method = chunks["ImageDataset.__getitem__"]
    assert method.kind == "method"
    lines = PY_SOURCE.splitlines()
    assert lines[method.start_line - 1].strip().startswith("def __getitem__")


def test_python_module_level_blocks_keep_line_numbers():
    blocks = [c for c in extract_python(PY_SOURCE) if c.kind == "module"]
    assert len(blocks) == 2
    assert blocks[0].start_line == 1 and "SEED = 42" in blocks[0].text
    assert blocks[0].summary == "Data utilities."
    lines = PY_SOURCE.splitlines()
    assert lines[blocks[1].start_line - 1].startswith("if __name__")


def test_python_with_syntax_error_falls_back_to_blocks():
    chunks = extract_python("def broken(:\n    pass\n")
    assert chunks and chunks[0].kind == "block"


def test_notebook_cells_carry_heading_and_output():
    nb = {
        "cells": [
            {"cell_type": "markdown", "source": ["# Training run\n", "notes"]},
            {"cell_type": "code", "source": "model.fit(x, y)",
             "outputs": [{"output_type": "stream", "text": ["loss 0.12\n"]}]},
            {"cell_type": "code", "source": "", "outputs": []},
            {"cell_type": "code", "source": ["1/0"],
             "outputs": [{"output_type": "error", "ename": "ZeroDivisionError",
                          "evalue": "division by zero"}]},
        ]
    }
    chunks = extract_notebook(json.dumps(nb))
    assert [c.start_line for c in chunks] == [1, 2, 4]  # empty cell skipped
    assert chunks[1].name == "cell 2 · Training run"
    assert "loss 0.12" in chunks[1].text
    assert "ZeroDivisionError: division by zero" in chunks[2].text


def test_markdown_sections_and_breadcrumbs():
    text = textwrap.dedent("""\
        ---
        title: Notes
        ---
        intro line

        # Setup
        install things

        ## GPU drivers
        ```bash
        # not a heading
        nvidia-smi
        ```

        # Results
        it worked
    """)
    chunks = extract_markdown(text)
    names = [c.name for c in chunks]
    assert names == ["(top of file)", "Setup", "Setup > GPU drivers", "Results"]
    gpu = chunks[2]
    assert "# not a heading" in gpu.text
    assert text.splitlines()[gpu.start_line - 1] == "## GPU drivers"


def test_long_markdown_section_is_split_with_correct_lines():
    paragraphs = [f"paragraph {i} " + "word " * 80 for i in range(12)]
    text = "# Big\n\n" + "\n\n".join(paragraphs) + "\n"
    chunks = extract_markdown(text)
    assert len(chunks) > 1
    lines = text.splitlines()
    for chunk in chunks:
        assert chunk.text.splitlines()[0] == lines[chunk.start_line - 1]


# --------------------------------------------------------------------------- #
# Query handling
# --------------------------------------------------------------------------- #

def test_query_terms_drop_stopwords_and_split_snake_case():
    assert query_terms("dove ho usato load_data for the GPU?") == [
        "usato", "load", "data", "gpu"]
    assert fts_query(["load", "gpu"]) == '"load"* OR "gpu"'


def test_split_identifiers():
    assert "Data Loader" in split_identifiers("x = DataLoader(ds)")
    assert split_identifiers("snake_case only") == ""


# --------------------------------------------------------------------------- #
# End to end
# --------------------------------------------------------------------------- #

@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("CELSUS_HOME", str(tmp_path / "home"))
    project = tmp_path / "project"
    project.mkdir()
    (project / "data.py").write_text(PY_SOURCE, encoding="utf-8")
    (project / "notes.md").write_text(
        "# Learning rate\n\nWarmup then cosine decay worked best.\n", encoding="utf-8")
    (project / ".env").write_text("API_KEY=do-not-index", encoding="utf-8")
    (project / "my_secrets.py").write_text("PASSWORD = 'hunter2'", encoding="utf-8")
    venv = project / "myenv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = x", encoding="utf-8")
    (venv / "lib.py").write_text("def vendored(): pass", encoding="utf-8")
    cache = project / "__pycache__"
    cache.mkdir()
    (cache / "junk.py").write_text("def junk(): pass", encoding="utf-8")

    config = cfg.Config(roots=[str(project)], model="hash")
    store = Store(config.db_path)
    yield config, store, project
    store.close()


def index(config, store, **kwargs):
    return run_index(config, store, HashEmbedder, **kwargs)


def test_index_skips_secrets_venvs_and_caches(workspace):
    config, store, project = workspace
    stats = index(config, store)
    assert stats.updated == 2
    paths = {os.path.basename(p) for p in store.known_files()}
    assert paths == {"data.py", "notes.md"}


def test_search_finds_function_at_its_line(workspace):
    config, store, project = workspace
    index(config, store)
    results = search(store, HashEmbedder(), "resize images from a folder")
    top = results[0]
    assert (top.name, top.kind, top.start_line) == ("load_images", "function", 7)
    assert top.path == str(project / "data.py")
    assert any("def load_images" in line for _, line in top.preview)


def test_search_filters_and_keyword_only_mode(workspace):
    config, store, _ = workspace
    index(config, store)
    notes = search(store, None, "cosine decay warmup")
    assert notes[0].kind == "section" and notes[0].name == "Learning rate"
    only_methods = search(store, HashEmbedder(), "images", kind="method")
    assert only_methods and all(r.kind == "method" for r in only_methods)
    assert search(store, HashEmbedder(), "images", path_contains="nowhere") == []


def test_reindex_is_incremental_and_reuses_vectors(workspace):
    config, store, project = workspace
    first = index(config, store)
    assert first.embedded > 0
    again = index(config, store)
    assert (again.updated, again.embedded, again.changed) == (0, 0, False)

    # Appending a function re-reads the file but embeds only the new chunk.
    source = project / "data.py"
    source.write_text(PY_SOURCE + "\n\ndef augment(image):\n    return image\n",
                      encoding="utf-8")
    third = index(config, store)
    assert (third.updated, third.embedded) == (1, 1)
    assert search(store, None, "augment")[0].name == "augment"


def test_deleted_files_leave_the_index(workspace):
    config, store, project = workspace
    index(config, store)
    (project / "notes.md").unlink()
    stats = index(config, store)
    assert stats.removed == 1
    assert search(store, None, "cosine decay") == []


def test_unreachable_folder_keeps_its_entries(workspace, tmp_path):
    config, store, project = workspace
    index(config, store)
    project.rename(tmp_path / "unplugged")
    stats = index(config, store)
    assert stats.removed == 0 and len(store.known_files()) == 2


def test_opened_results_rank_higher(workspace):
    config, store, project = workspace
    index(config, store)
    before = search(store, None, "images", limit=10)
    last = before[-1]
    for _ in range(200):
        store.record_open(last.path, last.name)
    after = search(store, None, "images", limit=10)
    position = [r.name for r in after].index(last.name)
    assert position < len(before) - 1


def test_config_round_trip(workspace):
    config, _, project = workspace
    config.editor = 'code -g "{path}":{line}'
    config.save()
    loaded = cfg.load()
    assert loaded.roots == [str(project)]
    assert loaded.editor == config.editor
    assert loaded.model == "hash"


# --------------------------------------------------------------------------- #
# In-place editing
# --------------------------------------------------------------------------- #

from celsus import edit, history, hotkey  # noqa: E402


def test_edit_replaces_only_the_region_and_keeps_crlf_and_bom(tmp_path):
    target = tmp_path / "mod.py"
    original = "a = 1\r\n\r\ndef f():\r\n    return 1\r\n\r\nb = 2\r\n"
    target.write_bytes(b"\xef\xbb\xbf" + original.encode("utf-8"))

    region = edit.load_region(str(target), 3, 4, indexed=edit.signature(str(target)))
    assert region.text == "def f():\n    return 1"
    saved = edit.save_region(region, "def f():\n    # più veloce\n    return 2")

    data = target.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf")
    assert data[3:].decode("utf-8") == (
        "a = 1\r\n\r\ndef f():\r\n    # più veloce\r\n    return 2\r\n\r\nb = 2\r\n")
    assert (saved.start_line, saved.end_line) == (3, 5)
    # The returned region is valid for a second save without reloading.
    edit.save_region(saved, "def f(): return 3")
    assert "def f(): return 3\r\n\r\nb = 2" in target.read_bytes().decode("utf-8-sig")


def test_edit_last_line_without_trailing_newline(tmp_path):
    target = tmp_path / "notes.md"
    target.write_bytes(b"# Title\nlast line")
    region = edit.load_region(str(target), 2, 2)
    edit.save_region(region, "changed")
    assert target.read_bytes() == b"# Title\nchanged"


def test_edit_refuses_stale_or_concurrently_modified_files(tmp_path):
    target = tmp_path / "mod.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")
    stale = (0, 0)
    with pytest.raises(edit.EditError, match="changed since it was indexed"):
        edit.load_region(str(target), 1, 1, indexed=stale)

    region = edit.load_region(str(target), 1, 1)
    target.write_text("x = 1\ny = 2\nz = 3 and more\n", encoding="utf-8")
    with pytest.raises(edit.EditError, match="Nothing was saved"):
        edit.save_region(region, "x = 100")
    assert target.read_text(encoding="utf-8").startswith("x = 1\n")
    assert not list(tmp_path.glob(".celsus-*"))  # no temp file left behind


def test_edit_refuses_notebooks_and_unencodable_text(tmp_path):
    with pytest.raises(edit.EditError, match="read-only"):
        edit.load_region(str(tmp_path / "nb.ipynb"), 1, 1)
    target = tmp_path / "legacy.txt"
    target.write_bytes("caff\xe8\n".encode("cp1252"))
    region = edit.load_region(str(target), 1, 1)
    assert region.encoding == "cp1252" and region.text == "caffè"
    with pytest.raises(edit.EditError, match="encoding"):
        edit.save_region(region, "caffè ☕")
    assert target.read_bytes() == "caff\xe8\n".encode("cp1252")


def test_history_keeps_most_recent_first_without_duplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("CELSUS_HOME", str(tmp_path))
    for query in ["one", "two", "three", "TWO ", "four", "five", "six"]:
        history.add(query)
    assert history.recent(5) == ["six", "five", "four", "TWO", "three"]


def test_hotkey_parsing():
    assert hotkey.parse("ctrl+alt+k") == (0x3, ord("K"))
    assert hotkey.parse("Alt + Shift + Space") == (0x5, 0x20)
    assert hotkey.parse("ctrl+f12") == (0x2, 0x7B)
    assert hotkey.pretty("ctrl+alt+k") == "Ctrl+Alt+K"
    for bad in ("k", "ctrl+", "ctrl+a+b", "ctrl+banana"):
        with pytest.raises(ValueError):
            hotkey.parse(bad)


def test_data_listings_are_not_indexed_but_prose_is(tmp_path):
    from celsus.extract import extract

    ids = tmp_path / "train.txt"
    ids.write_text("\n".join(str(n) for n in range(1, 400)), encoding="utf-8")
    labels = tmp_path / "labels.txt"
    labels.write_text("\n".join(f"img_{n}.jpg 0.5 0.5 0.1 0.2" for n in range(100)),
                      encoding="utf-8")
    prose = tmp_path / "todo.txt"
    prose.write_text("\n".join(f"Remember to check the loss curve of run {n}"
                               for n in range(30)), encoding="utf-8")
    short = tmp_path / "short.txt"
    short.write_text("42\n43\n", encoding="utf-8")
    assert extract(ids) == [] and extract(labels) == []
    assert extract(prose) and extract(short)


# --------------------------------------------------------------------------- #
# Skinned window backend
# --------------------------------------------------------------------------- #

def test_web_backend_search_edit_and_theme(workspace, monkeypatch):
    from celsus.ui.backend import THEMES, Api, Backend

    config, store, project = workspace
    index(config, store)
    config.save()
    backend = Backend(config, watch=False)
    api = Api(backend)
    assert not [n for n in dir(api) if not n.startswith("_") and n not in {
        "info", "search", "recent", "remember", "open", "begin_edit",
        "save_edit", "cancel_edit", "set_theme", "hide", "quit"}]

    found = api.search("  cosine   decay ")
    item = found["items"][0]
    assert item["name"] == "Learning rate" and item["where"] == "notes.md:1"
    assert "cosine" in found["terms"] and "Warmup" in item["text"]
    assert api.search("   ") == {"items": [], "terms": []}

    func = api.search("load_images")["items"][0]
    started = api.begin_edit(func)
    assert started["ok"] and started["text"].startswith("@cache")
    saved = api.save_edit(started["text"] + "\n# tweaked")
    assert saved == {"ok": True, "file": "data.py", "start": 7, "end": 11}
    assert "# tweaked" in (project / "data.py").read_text(encoding="utf-8")
    assert api.save_edit("again")["ok"] is False   # nothing open any more

    hidden, opened = [], []
    backend.on_hide = lambda: hidden.append(True)
    monkeypatch.setattr("celsus.ui.backend.launch_editor",
                        lambda cmd, path, line: opened.append((path, line)))
    api.open(func)
    assert opened == [(func["path"], 7)] and hidden == [True]

    assert api.set_theme("player") == "player" and cfg.load().theme == "player"
    assert api.set_theme("nonsense") == "player"
    assert api.info()["themes"] == list(THEMES)
    api.remember("cosine decay")
    assert api.recent()[0] == "cosine decay"
    backend.store.close()


def test_web_backend_refuses_stale_edits(workspace):
    from celsus.ui.backend import Backend

    config, store, project = workspace
    index(config, store)
    backend = Backend(config, watch=False)
    func = backend.search("load_images")["items"][0]
    (project / "data.py").write_text("# rewritten\n" + PY_SOURCE, encoding="utf-8")
    result = backend.begin_edit(func)
    assert result["ok"] is False and "changed since it was indexed" in result["error"]
    backend.store.close()


def test_every_skin_and_font_ships():
    import pathlib
    from celsus.ui.backend import THEMES

    web = pathlib.Path(__import__("celsus.ui", fromlist=["x"]).__file__).parent / "web"
    for name in THEMES:
        assert (web / "themes" / f"{name}.css").is_file()
    css = (web / "base.css").read_text(encoding="utf-8")
    for font in re.findall(r'url\("(fonts/[^"]+)"\)', css):
        assert (web / font).read_bytes()[:4] == b"wOF2"
        assert (web / "fonts" / "licenses" / (pathlib.Path(font).stem + ".txt")).is_file()
