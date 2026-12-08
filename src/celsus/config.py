"""Configuration: where celsus lives, what it indexes and what it never touches."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

DEFAULT_EXCLUDE_DIRS = [
    ".git", ".hg", ".svn", "__pycache__", ".ipynb_checkpoints", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".tox", ".venv", "venv",
    "node_modules", "site-packages", "dist", "build", ".idea", ".vscode",
    "*.egg-info", "wandb", "mlruns", "lightning_logs", "checkpoints",
]

# Files that may hold secrets are never read, whatever their extension.
DEFAULT_EXCLUDE_FILES = [
    ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*",
    "*secret*", "*credential*", ".netrc", ".pypirc",
    "*.min.js", "*.lock", "package-lock.json",
]


def home() -> Path:
    """Directory holding the config, the index, the model cache and quick notes."""
    return Path(os.environ.get("CELSUS_HOME") or Path.home() / ".celsus")


@dataclass
class Config:
    roots: list[str] = field(default_factory=list)
    model: str = DEFAULT_MODEL
    editor: str = "code -g {path}:{line}"
    hotkey: str = "auto"   # or e.g. "ctrl+alt+k"
    theme: str = "frost"   # frost | player | desktop | cyber
    max_file_mb: float = 2.0
    max_notebook_mb: float = 30.0
    exclude_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_DIRS))
    exclude_files: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_FILES))

    @property
    def path(self) -> Path:
        return home() / "config.toml"

    @property
    def db_path(self) -> Path:
        return home() / "index.db"

    @property
    def notes_dir(self) -> Path:
        return home() / "notes"

    @property
    def model_dir(self) -> Path:
        return home() / "models"

    def all_roots(self) -> list[Path]:
        """Configured folders plus celsus's own quick-notes folder."""
        roots = [Path(r) for r in self.roots]
        if self.notes_dir.exists():
            roots.append(self.notes_dir)
        return roots

    def save(self) -> None:
        home().mkdir(parents=True, exist_ok=True)
        lines = ["# celsus configuration. Edit freely; run `celsus index` afterwards.", ""]
        for key in ("model", "editor", "hotkey", "theme", "max_file_mb", "max_notebook_mb",
                    "roots", "exclude_dirs", "exclude_files"):
            lines.append(f"{key} = {_toml(getattr(self, key))}")
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _toml(value) -> str:
    if isinstance(value, list):
        if not value:
            return "[]"
        return "[\n" + "".join(f"    {_toml(v)},\n" for v in value) + "]"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return repr(value)


def load() -> Config:
    config = Config()
    if config.path.exists():
        data = tomllib.loads(config.path.read_text(encoding="utf-8"))
        for key, value in data.items():
            if hasattr(config, key) and not isinstance(getattr(Config, key, None), property):
                setattr(config, key, value)
    return config


def normalize_root(folder: str) -> str:
    return str(Path(folder).expanduser().resolve())
