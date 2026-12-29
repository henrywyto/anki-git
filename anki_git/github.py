# anki-git: keep Anki decks in step with GitHub. Licence: AGPL-3.0-or-later.
"""GitHub access. No Anki imports, so it can be tested on its own."""
from __future__ import annotations

import base64
import hashlib
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import quote

import requests

API = "https://api.github.com"
MAX_BYTES = 100 * 1024 * 1024  # GitHub's limit for reading one file through its API
TIMEOUT = (10, 60)


class GitHubError(Exception):
    """The message is written for the user."""


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class RemoteDeck:
    path: str
    sha: str
    size: int


def parse_repo(text: str) -> str:
    """Turn 'owner/name' or any github.com link to a repo into 'owner/name'."""
    text = text.strip()
    text = re.sub(r"^(https?://)?(www\.)?github\.com/", "", text, flags=re.I)
    text = re.sub(r"^git@github\.com:", "", text, flags=re.I)
    parts = re.split(r"[?#]", text)[0].strip("/").split("/")
    if len(parts) >= 2:
        owner, name = parts[0], re.sub(r"\.git$", "", parts[1])
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", owner)
            and re.fullmatch(r"[A-Za-z0-9._-]+", name)
            and name not in (".", "..")
        ):
            return f"{owner}/{name}"
    raise GitHubError("Enter the repo as owner/name, or paste its github.com link.")


@dataclass(frozen=True)
class Listing:
    """The files on a repo's default branch."""

    branch: str
    files: dict[str, tuple[str, int]]  # path: (sha, size)

    def decks(self) -> dict[str, RemoteDeck]:
        found = [p for p in self.files if p.lower().endswith(".apkg")]
        return {p: RemoteDeck(p, *self.files[p]) for p in sorted(found, key=str.lower)}


class _Moved(Exception):
    """The branch changed while a commit was being made."""


def _call(
    method: str,
    url: str,
    token: str,
    accept: str = "application/vnd.github+json",
    stream: bool = False,
    body: Optional[dict] = None,
) -> requests.Response:
    headers = {
        "Accept": accept,
        "User-Agent": "anki-git",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    writing = method != "GET"
    try:
        # requests drops the Authorization header if GitHub redirects to another host
        reply = requests.request(
            method, url, headers=headers, timeout=TIMEOUT, stream=stream, json=body
        )
    except requests.RequestException as exc:
        raise GitHubError(
            "Couldn't reach GitHub. Check your internet connection."
        ) from exc
    code = reply.status_code
    if code in (200, 201):
        return reply
    limited = reply.headers.get("X-RateLimit-Remaining") == "0"
    reply.close()
    if code == 401:
        raise GitHubError("GitHub rejected the token. It may have expired.")
    if code == 429 or (code == 403 and limited):
        raise GitHubError("GitHub's hourly limit was reached. Try again later.")
    if writing and code in (403, 404):
        raise GitHubError(
            "This token can't make changes to the repo. "
            "It needs the permission Contents: Read and write."
        )
    if writing and code in (409, 422):
        raise _Moved()
    if code == 403:
        raise GitHubError(
            "The token isn't allowed to read this repo."
            if token
            else "GitHub refused access to this repo."
        )
    if code == 404:
        if token:
            raise GitHubError(
                "Repo not found. Check the name, and that the token can read it."
            )
        raise GitHubError(
            "Repo not found. Check the name. If it's private, add a token."
        )
    if code == 409:
        raise GitHubError("This repo is empty.")
    raise GitHubError(f"GitHub returned an error ({code}). Try again later.")


def _json(url: str, token: str, method: str = "GET", body: Optional[dict] = None) -> dict:
    try:
        data = _call(method, url, token, body=body).json()
    except (ValueError, requests.RequestException) as exc:
        raise GitHubError("GitHub sent a reply that couldn't be read.") from exc
    if not isinstance(data, dict):
        raise GitHubError("GitHub sent a reply that couldn't be read.")
    return data


def _tree(repo: str, ref: str, token: str) -> dict[str, tuple[str, int]]:
    tree = _json(
        f"{API}/repos/{repo}/git/trees/{quote(ref, safe='')}?recursive=1", token
    )
    if tree.get("truncated"):
        # A partial list could make a followed deck look deleted.
        raise GitHubError("This repo has too many files for GitHub to list.")
    return {
        e["path"]: (e["sha"], e.get("size", 0))
        for e in tree.get("tree", [])
        if e.get("type") == "blob"
    }


def read_repo(repo: str, token: str = "") -> Listing:
    branch = _json(f"{API}/repos/{repo}", token).get("default_branch") or "main"
    return Listing(branch, _tree(repo, branch, token))


def read_blob(repo: str, sha: str, token: str = "") -> bytes:
    """A small file's content."""
    try:
        return _call(
            "GET", f"{API}/repos/{repo}/git/blobs/{sha}", token,
            "application/vnd.github.raw+json",
        ).content
    except requests.RequestException as exc:
        raise GitHubError("The download was interrupted. Try again.") from exc


def _write_blob(repo: str, data: bytes, token: str) -> str:
    body = {"content": base64.b64encode(data).decode(), "encoding": "base64"}
    return _json(f"{API}/repos/{repo}/git/blobs", token, "POST", body)["sha"]


def check_can_write(repo: str, token: str) -> None:
    """Raise unless the token can write. Leaves the repo's files and history alone:
    this stores a scrap of data that no commit refers to, which GitHub discards."""
    if not token:
        raise GitHubError("To send edits, add a token for this repo.")
    try:
        _write_blob(repo, b"anki-git access check\n", token)
    except _Moved:
        raise GitHubError("This repo is empty.") from None


def commit(
    repo: str,
    branch: str,
    token: str,
    build: Callable[[dict[str, tuple[str, int]]], tuple[dict[str, Optional[bytes]], str]],
) -> bool:
    """Change several files in one commit, without overwriting anyone else's work.

    `build(files)` gets the branch's current files and returns ({path: new content, or
    None to delete}, message). It runs again if the branch moves in the meantime.
    Returns False if there was nothing to change."""
    base = f"{API}/repos/{repo}/git"
    name = quote(branch, safe="/")
    for _ in range(4):
        head = _json(f"{base}/ref/heads/{name}", token)["object"]["sha"]
        root = _json(f"{base}/commits/{head}", token)["tree"]["sha"]
        changes, message = build(_tree(repo, root, token))
        if not changes:
            return False
        try:
            entries: list[dict[str, Any]] = [
                {
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": None if data is None else _write_blob(repo, data, token),
                }
                for path, data in changes.items()
            ]
            tree = _json(f"{base}/trees", token, "POST", {"base_tree": root, "tree": entries})
            made = _json(
                f"{base}/commits", token, "POST",
                {"message": message, "tree": tree["sha"], "parents": [head]},
            )
            _json(
                f"{base}/refs/heads/{name}", token, "PATCH",
                {"sha": made["sha"], "force": False},
            )
            return True
        except _Moved:
            continue
    raise GitHubError(
        "GitHub didn't accept the change. The branch may be protected, or busy. Try again."
    )


def download(
    repo: str,
    deck: RemoteDeck,
    dest: str,
    token: str = "",
    progress: Optional[Callable[[int, int], bool]] = None,
) -> None:
    """Save the exact version `deck.sha` to `dest` and check it arrived intact.

    `progress(done, total)` may return False to cancel."""
    if deck.size > MAX_BYTES:
        raise GitHubError("This deck is over 100 MB, the most GitHub lets anki-git read.")
    reply = _call(
        "GET",
        f"{API}/repos/{repo}/git/blobs/{deck.sha}",
        token,
        "application/vnd.github.raw+json",
        stream=True,
    )
    size = deck.size or int(reply.headers.get("Content-Length") or 0)
    done = 0
    head = b""
    try:
        with reply, open(dest, "wb") as out:
            for chunk in reply.iter_content(256 * 1024):
                out.write(chunk)
                head = head or chunk[:64]
                done += len(chunk)
                if progress and progress(done, size) is False:
                    raise Cancelled()
    except requests.RequestException as exc:
        raise GitHubError("The download was interrupted. Try again.") from exc
    digest = hashlib.sha1(b"blob %d\0" % done)  # how git names a file's content
    with open(dest, "rb") as saved:
        while chunk := saved.read(1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != deck.sha:
        os.unlink(dest)
        raise GitHubError("The download arrived damaged. Try again.")
    if head.startswith(b"version https://git-lfs"):
        raise GitHubError("This deck is stored with Git LFS, which isn't supported.")
    if not head.startswith(b"PK"):
        raise GitHubError("This file isn't a valid Anki deck.")
