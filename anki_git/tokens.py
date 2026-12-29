# anki-git: keep Anki decks in step with GitHub. Licence: AGPL-3.0-or-later.
"""GitHub tokens, kept in one local file that is never synced to AnkiWeb."""
from __future__ import annotations

import json
import os


class Tokens:
    def __init__(self, path: str) -> None:
        self.path = path

    def _read(self) -> dict[str, str]:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, repo: str) -> str:
        return self._read().get(repo.lower(), "")

    def set(self, repo: str, token: str) -> None:
        data = self._read()
        if token:
            data[repo.lower()] = token
        else:
            data.pop(repo.lower(), None)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        # Readable only by this user, where the system supports it
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)
