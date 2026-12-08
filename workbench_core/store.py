"""Append-only conversation storage and small JSON state files.

Every message is stored as one JSON line so a crash can lose at most the line
being written and a restart rebuilds the conversation by reading the file again.
"""

import json
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        (self.root / "conversations").mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._cache = {}

    def _path(self, project, desk):
        return self.root / "conversations" / f"{project}--{desk}.jsonl"

    def messages(self, project, desk, after=0):
        key = (project, desk)
        with self._lock:
            if key not in self._cache:
                self._cache[key] = self._load(self._path(project, desk))
            return [m for m in self._cache[key] if m["id"] > after]

    @staticmethod
    def _load(path):
        items = []
        if not path.exists():
            return items
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return items

    def append(self, project, desk, role, text, **extra):
        self.messages(project, desk)
        key = (project, desk)
        with self._lock:
            items = self._cache[key]
            entry = {"id": (items[-1]["id"] + 1) if items else 1, "at": now(),
                     "role": role, "text": text, **extra}
            with self._path(project, desk).open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                handle.flush()
            items.append(entry)
            return entry

    def backup(self, destination: Path):
        """Copy state into destination/<UTC date> once per day. Returns the folder or None."""
        destination = Path(destination)
        target = destination / now()[:10]
        if target.exists():
            return None
        destination.mkdir(parents=True, exist_ok=True)
        partial = destination / f".{target.name}.partial"
        if partial.exists():
            shutil.rmtree(partial)
        with self._lock:
            shutil.copytree(self.root, partial, ignore=shutil.ignore_patterns("*.tmp"))
        partial.rename(target)
        return target

    def read_json(self, name, default):
        path = self.root / f"{name}.json"
        with self._lock:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                return default

    def write_json(self, name, value):
        path = self.root / f"{name}.json"
        temp = path.with_suffix(".tmp")
        with self._lock:
            temp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
            temp.replace(path)

    def update_json(self, name, default_factory, mutator):
        """Atomically read, mutate, and replace a JSON state file under one lock."""
        with self._lock:
            doc = self.read_json(name, None)
            if doc is None:
                doc = default_factory() if callable(default_factory) else dict(default_factory)
            result = mutator(doc)
            self.write_json(name, doc)
            return doc if result is None else result
