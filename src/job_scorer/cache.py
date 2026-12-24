"""A cache of JSON files that only their owner can read, since results quote the resume."""

import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any


def default_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base else Path.home() / ".cache") / "job-scorer"


class Cache:
    def __init__(self, directory: Path, enabled: bool = True) -> None:
        self.directory = directory
        self.enabled = enabled

    def _path(self, kind: str, key: str) -> Path:
        return self.directory / kind / f"{hashlib.sha256(key.encode()).hexdigest()}.json"

    def get(self, kind: str, key: str, max_age: float | None = None) -> Any:
        """Returns None for an entry that is missing, too old or damaged."""
        if not self.enabled:
            return None
        path = self._path(kind, key)
        try:
            if max_age is not None and time.time() - path.stat().st_mtime > max_age:
                return None
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def put(self, kind: str, key: str, value: Any) -> None:
        if not self.enabled:
            return
        path = self._path(kind, key)
        for directory in (self.directory, path.parent):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # mkstemp creates the file for its owner only, and the rename makes the write atomic.
        handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(value, file)
        Path(temporary).replace(path)

    def clear(self) -> None:
        """Removes only the folders that this class writes."""
        for kind in ("feeds", "results"):
            shutil.rmtree(self.directory / kind, ignore_errors=True)
