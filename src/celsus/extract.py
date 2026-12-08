"""Turn files into meaningful chunks.

Each extractor splits a file along its natural structure rather than into
arbitrary windows:

* Python      -> one chunk per function, method and class, plus module-level code
* Notebooks   -> one chunk per cell (with its text output)
* Markdown    -> one chunk per heading section
* Anything else that looks like text -> blank-line-aware line windows
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path

PYTHON_EXTS = {".py", ".pyi"}
NOTEBOOK_EXTS = {".ipynb"}
MARKDOWN_EXTS = {".md", ".markdown", ".qmd", ".rmd"}
TEXT_EXTS = {".txt", ".rst", ".org"}
GENERIC_CODE_EXTS = {
    ".r", ".sql", ".js", ".ts", ".jsx", ".tsx", ".sh", ".ps1", ".jl",
    ".c", ".h", ".cpp", ".hpp", ".java", ".go", ".rs", ".toml", ".yaml", ".yml",
}
SUPPORTED_EXTS = (
    PYTHON_EXTS | NOTEBOOK_EXTS | MARKDOWN_EXTS | TEXT_EXTS | GENERIC_CODE_EXTS
)

MAX_SECTION_CHARS = 2400   # markdown sections longer than this are split
WINDOW_LINES = 60          # generic fallback window
MAX_OUTPUT_CHARS = 600     # notebook output kept per cell


@dataclass(slots=True)
class Chunk:
    kind: str          # function | method | class | module | cell | section | block
    name: str          # qualified name, heading breadcrumb, or "cell 7"
    start_line: int    # 1-based; for notebooks this is the cell number
    end_line: int
    text: str
    summary: str = ""  # docstring / first meaningful line, used to boost search


def read_text(path: Path) -> str:
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def extract(path: Path) -> list[Chunk]:
    """Extract chunks from a file. Unknown or unreadable files yield nothing."""
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        return []
    text = read_text(path)
    if "\x00" in text:
        return []  # binary file with a text extension
    if ext in PYTHON_EXTS:
        chunks = extract_python(text)
    elif ext in NOTEBOOK_EXTS:
        chunks = extract_notebook(text)
    elif ext in MARKDOWN_EXTS:
        chunks = extract_markdown(text)
    else:
        if ext in TEXT_EXTS and looks_like_data(text):
            return []
        chunks = extract_generic(text)
    return [c for c in chunks if c.text.strip()]


def looks_like_data(text: str) -> bool:
    """True for text files that are lists of ids, numbers or paths rather than
    something a person wrote (dataset splits, label files, logs of values)."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 20:
        return False
    sample = lines[:500]
    # Prose has several words per line, and the words are mostly letters.
    wordy = sum(
        1 for line in sample
        if len(line.split()) >= 3 and sum(c.isalpha() for c in line) > len(line) / 2
    )
    return wordy / len(sample) < 0.2


# --------------------------------------------------------------------------- #
# Python
# --------------------------------------------------------------------------- #

_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _node_start(node: ast.AST) -> int:
    decorators = getattr(node, "decorator_list", [])
    return min([node.lineno] + [d.lineno for d in decorators])


def _first_line(text: str) -> str:
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()
    return ""


def extract_python(source: str) -> list[Chunk]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return extract_generic(source)

    lines = source.splitlines()
    chunks: list[Chunk] = []

    def src(start: int, end: int) -> str:
        return "\n".join(lines[start - 1 : end])

    def add_function(node, prefix: str) -> None:
        start = _node_start(node)
        chunks.append(
            Chunk(
                kind="method" if prefix else "function",
                name=f"{prefix}{node.name}",
                start_line=start,
                end_line=node.end_lineno,
                text=src(start, node.end_lineno),
                summary=_first_line(ast.get_docstring(node) or ""),
            )
        )

    def add_class(node: ast.ClassDef, prefix: str) -> None:
        qualname = f"{prefix}{node.name}"
        start = _node_start(node)
        members = [n for n in node.body if isinstance(n, _DEF_NODES)]
        # The class chunk is the header, docstring and attributes: everything
        # up to the first method. Methods get chunks of their own.
        header_end = (_node_start(members[0]) - 1) if members else node.end_lineno
        header = src(start, max(header_end, start)).rstrip()
        if members:
            outline = ", ".join(m.name for m in members)
            header += f"\n    # members: {outline}"
        chunks.append(
            Chunk(
                kind="class",
                name=qualname,
                start_line=start,
                end_line=node.end_lineno,
                text=header,
                summary=_first_line(ast.get_docstring(node) or ""),
            )
        )
        for member in members:
            if isinstance(member, ast.ClassDef):
                add_class(member, f"{qualname}.")
            else:
                add_function(member, f"{qualname}.")

    covered: list[tuple[int, int]] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            add_class(node, "")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add_function(node, "")
        else:
            continue
        covered.append((_node_start(node), node.end_lineno))

    # Whatever is left at module level (imports, constants, script code) is
    # grouped into contiguous blocks between the definitions.
    module_doc = _first_line(ast.get_docstring(tree) or "")
    cursor = 1
    for start, end in covered + [(len(lines) + 1, len(lines) + 1)]:
        if start > cursor:
            block = src(cursor, start - 1)
            if block.strip():
                first = cursor + next(
                    i for i, l in enumerate(lines[cursor - 1 : start - 1]) if l.strip()
                )
                chunks.append(
                    Chunk(
                        kind="module",
                        name="module-level code",
                        start_line=first,
                        end_line=start - 1,
                        text=block.strip("\n"),
                        summary=module_doc if cursor == 1 else "",
                    )
                )
        cursor = end + 1

    chunks.sort(key=lambda c: c.start_line)
    return chunks


# --------------------------------------------------------------------------- #
# Notebooks
# --------------------------------------------------------------------------- #

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def _join(value) -> str:
    return "".join(value) if isinstance(value, list) else (value or "")


def _cell_output(cell: dict) -> str:
    parts: list[str] = []
    for out in cell.get("outputs", []):
        kind = out.get("output_type")
        if kind == "stream":
            parts.append(_join(out.get("text")))
        elif kind in ("execute_result", "display_data"):
            parts.append(_join(out.get("data", {}).get("text/plain")))
        elif kind == "error":
            parts.append(f"{out.get('ename', '')}: {out.get('evalue', '')}")
    text = "\n".join(p for p in parts if p).strip()
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + " ..."
    return text


def extract_notebook(raw: str) -> list[Chunk]:
    try:
        nb = json.loads(raw)
    except json.JSONDecodeError:
        return []
    cells = nb.get("cells")
    if cells is None:  # nbformat 3
        cells = [c for ws in nb.get("worksheets", []) for c in ws.get("cells", [])]

    chunks: list[Chunk] = []
    heading = ""
    for number, cell in enumerate(cells, start=1):
        source = _join(cell.get("source", cell.get("input"))).strip()
        if not source:
            continue
        cell_type = cell.get("cell_type")
        if cell_type == "markdown":
            for line in source.splitlines():
                match = _HEADING.match(line)
                if match:
                    heading = match.group(2)
                    break
            text, summary = source, _first_line(source).lstrip("# ")
        elif cell_type == "code":
            output = _cell_output(cell)
            text = source + (f"\n\n# --- output ---\n{output}" if output else "")
            summary = heading
        else:
            continue
        label = f"cell {number}" + (f" · {heading}" if heading else "")
        chunks.append(
            Chunk(
                kind="cell",
                name=label,
                start_line=number,
                end_line=number,
                text=text,
                summary=summary,
            )
        )
    return chunks


# --------------------------------------------------------------------------- #
# Markdown / notes
# --------------------------------------------------------------------------- #

_FENCE = re.compile(r"^\s*(```|~~~)")


def extract_markdown(text: str) -> list[Chunk]:
    lines = text.splitlines()
    sections: list[tuple[str, int, int]] = []  # (breadcrumb, start, end)
    trail: list[tuple[int, str]] = []
    start = 1
    crumb = ""
    in_fence = False

    # Skip YAML front matter when looking for headings (Quarto / Jekyll).
    body_start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                body_start = i + 1
                break

    for i, line in enumerate(lines, start=1):
        if i <= body_start:
            continue
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING.match(line)
        if not match:
            continue
        if i > start:
            sections.append((crumb, start, i - 1))
        level = len(match.group(1))
        trail = [(lv, t) for lv, t in trail if lv < level] + [(level, match.group(2))]
        crumb = " > ".join(t for _, t in trail)
        start = i
    sections.append((crumb, start, len(lines)))

    chunks: list[Chunk] = []
    for crumb, first, last in sections:
        body = "\n".join(lines[first - 1 : last])
        if not body.strip():
            continue
        for part_start, part_end, part in _split_long(body, first):
            summary = next(
                (l.strip() for l in part.splitlines()
                 if l.strip() and not _HEADING.match(l)),
                "",
            )
            chunks.append(
                Chunk(
                    kind="section",
                    name=crumb or "(top of file)",
                    start_line=part_start,
                    end_line=part_end,
                    text=part,
                    summary=summary[:200],
                )
            )
    return chunks


def _split_long(body: str, first_line: int) -> list[tuple[int, int, str]]:
    """Split an over-long section at blank lines, keeping line numbers."""
    if len(body) <= MAX_SECTION_CHARS:
        return [(first_line, first_line + body.count("\n"), body)]
    parts: list[tuple[int, int, str]] = []
    buf: list[str] = []
    buf_start = first_line
    size = 0
    lines = body.splitlines()
    for offset, line in enumerate(lines):
        buf.append(line)
        size += len(line) + 1
        at_break = not line.strip() or offset == len(lines) - 1
        if (size >= MAX_SECTION_CHARS and at_break) or size >= MAX_SECTION_CHARS * 2:
            parts.append((buf_start, first_line + offset, "\n".join(buf)))
            buf, size, buf_start = [], 0, first_line + offset + 1
    if buf and "".join(buf).strip():
        parts.append((buf_start, first_line + len(lines) - 1, "\n".join(buf)))
    return parts


# --------------------------------------------------------------------------- #
# Generic fallback
# --------------------------------------------------------------------------- #

def extract_generic(text: str) -> list[Chunk]:
    lines = text.splitlines()
    chunks: list[Chunk] = []
    start = 0
    while start < len(lines):
        end = min(start + WINDOW_LINES, len(lines))
        # Prefer to cut at a blank line in the last third of the window.
        if end < len(lines):
            for i in range(end, start + (WINDOW_LINES * 2) // 3, -1):
                if not lines[i - 1].strip():
                    end = i
                    break
        block = "\n".join(lines[start:end])
        if block.strip():
            chunks.append(
                Chunk(
                    kind="block",
                    name=f"lines {start + 1}-{end}",
                    start_line=start + 1,
                    end_line=end,
                    text=block,
                    summary=_first_line(block)[:200],
                )
            )
        start = end
    return chunks
