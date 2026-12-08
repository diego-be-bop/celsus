"""Quick in-place edits: replace a range of lines in a file, and nothing else.

The editor keeps no drafts and no history. To make that safe, a save only
goes through if the file is byte-for-byte the one that was loaded; the file's
encoding, byte-order mark and line endings are preserved, and the write is
atomic (temp file, then rename).
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

_LINE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+")


class EditError(Exception):
    """The edit cannot be made safely; the message says why."""


@dataclass
class Region:
    path: str
    start_line: int      # 1-based, inclusive
    end_line: int
    text: str            # the lines as shown to the user, joined with "\n"
    encoding: str
    newline: str
    signature: tuple[int, int]  # (mtime_ns, size) when loaded


def signature(path: str) -> tuple[int, int]:
    info = os.stat(path)
    return info.st_mtime_ns, info.st_size


def _decode(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig"), "utf-8-sig"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1252"), "cp1252"


def _split(text: str) -> list[str]:
    """Split into lines keeping their endings (only real newlines count)."""
    return _LINE.findall(text)


def load_region(path: str, start_line: int, end_line: int,
                indexed: tuple[int, int] | None = None) -> Region:
    """Read lines start..end from disk. `indexed` is the file's signature as
    recorded in the index; if the file has changed since, the line numbers
    can no longer be trusted and the edit is refused."""
    if Path(path).suffix.lower() == ".ipynb":
        raise EditError("Notebook cells are read-only here. Press Enter to open "
                        "the notebook instead.")
    try:
        current = signature(path)
        data = Path(path).read_bytes()
    except OSError as error:
        raise EditError(f"Cannot read the file: {error}") from error
    if indexed is not None and current != indexed:
        raise EditError("The file changed since it was indexed. Refreshing the "
                        "index; try again in a moment.")
    text, encoding = _decode(data)
    lines = _split(text)
    if not 1 <= start_line <= end_line <= len(lines):
        raise EditError("The file no longer has those lines. Refreshing the index.")
    block = lines[start_line - 1 : end_line]
    newline = "\r\n" if "\r\n" in text else "\n"
    return Region(
        path=path,
        start_line=start_line,
        end_line=end_line,
        text="\n".join(line.rstrip("\r\n") for line in block),
        encoding=encoding,
        newline=newline,
        signature=current,
    )


def save_region(region: Region, new_text: str) -> Region:
    """Write `new_text` over the region's lines. Returns the updated region."""
    path = Path(region.path)
    try:
        if signature(region.path) != region.signature:
            raise EditError("The file was modified by another program while you "
                            "were editing. Nothing was saved.")
        text, _ = _decode(path.read_bytes())
    except OSError as error:
        raise EditError(f"Cannot read the file: {error}") from error

    lines = _split(text)
    old_block = lines[region.start_line - 1 : region.end_line]
    had_final_newline = bool(old_block) and old_block[-1].endswith(("\n", "\r"))
    new_lines = new_text.split("\n")
    block = region.newline.join(new_lines) + (region.newline if had_final_newline else "")
    updated = "".join(lines[: region.start_line - 1]) + block \
        + "".join(lines[region.end_line :])
    try:
        payload = updated.encode(region.encoding)
    except UnicodeEncodeError as error:
        raise EditError(f"A character cannot be saved in this file's encoding "
                        f"({region.encoding}): {error.object[error.start]!r}") from error

    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".celsus-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as temp:
            temp.write(payload)
        os.replace(temp_name, path)
    except OSError as error:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise EditError(f"Could not save: {error}") from error

    return Region(
        path=region.path,
        start_line=region.start_line,
        end_line=region.start_line + len(new_lines) - 1,
        text=new_text,
        encoding=region.encoding,
        newline=region.newline,
        signature=signature(region.path),
    )
