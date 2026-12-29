# anki-git: keep Anki decks in step with GitHub. Licence: AGPL-3.0-or-later.
"""Find what the user changed in a deck, and describe it in a small JSON file.

The file sits beside the deck in the repo, at local-edits/<deck name>.json. Each note is
listed under its Anki GUID, with the old and new text of every field that changed."""
from __future__ import annotations

import html
import json
import os
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import unquote

from anki.collection import Collection

from .package import Base, all_notes, note_shape

PERSONAL_TAGS = {"leech", "marked"}
MAX_MEDIA = 20 * 1024 * 1024
EDIT, ADD, DELETE, WITHDRAW = "edit", "add", "delete", "withdraw"


def edits_path(deck_path: str) -> str:
    folder, name = posixpath.split(deck_path)
    return posixpath.join(folder, "local-edits", posixpath.splitext(name)[0] + ".json")


def media_path(deck_path: str, name: str) -> str:
    return posixpath.join(posixpath.dirname(edits_path(deck_path)), "media", name)


def parse(data: Optional[bytes]) -> dict[str, dict]:
    """The notes in an edits file. Raises ValueError if it can't be understood."""
    if not data:
        return {}
    doc = json.loads(data.decode("utf-8"))
    if not isinstance(doc, dict) or doc.get("format") != 1:
        raise ValueError("unknown format")
    notes = doc.get("notes")
    if not isinstance(notes, dict):
        raise ValueError("no notes")
    return notes


def dump(deck_path: str, notes: dict[str, dict]) -> bytes:
    doc = {
        "format": 1,
        "about": "Card edits sent from Anki by anki-git, waiting to be added to the deck.",
        "deck": posixpath.basename(deck_path),
        "notes": dict(sorted(notes.items())),
    }
    return (json.dumps(doc, ensure_ascii=False, indent=1) + "\n").encode()


@dataclass
class Change:
    guid: str
    kind: str
    entry: Optional[dict]  # None takes back an edit sent earlier
    title: str
    detail: str
    media: list[str] = field(default_factory=list)


def media_names(text: str) -> set[str]:
    found = re.findall(r"""\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>"']+))""", text, re.I)
    names = {html.unescape(a or b or c) for a, b, c in found}
    names |= {html.unescape(n) for n in re.findall(r"\[sound:([^\]]+)\]", text)}
    return {unquote(n) for n in names if not re.match(r"(?i)(https?|data|file):", n)}


def plain(text: str, limit: int = 0) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</(div|p|li)>", " ", text)
    text = re.sub(r"(?i)<img[^>]*>", "[image]", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub(r"\{\{c\d+::(.*?)(::.*?)?\}\}", r"\1", text)
    text = " ".join(text.split())
    return text[: limit - 1] + "…" if limit and len(text) > limit else text


def _title(fields: list[str]) -> str:
    return next((t for t in (plain(f, 90) for f in fields) if t), "(no text)")


def _same(a: dict, b: Optional[dict]) -> bool:
    """Whether two entries are the same edit, made from the same starting text."""

    def key(e: dict) -> Any:
        tags = e.get("tags", [])
        if isinstance(tags, dict):
            tags = [["+", *sorted(tags.get("add", []))], ["-", *sorted(tags.get("remove", []))]]
        else:
            tags = sorted(tags)
        return e.get("action"), e.get("fields", {}), tags, e.get("deck")

    return b is not None and key(a) == key(b)


def find_changes(
    col: Collection, base: Base, sent: dict[str, dict], other_guids: set[str]
) -> tuple[list[Change], list[str]]:
    """Everything in this deck that differs from the imported version and isn't in
    `sent` yet, plus notes about anything that can't be sent.

    `other_guids` are notes of other followed decks, which aren't new here."""
    mine = all_notes(col)
    changes: list[Change] = []
    skipped: list[str] = []

    for guid, (mid, old_fields, old_tags) in base.notes.items():
        note = mine.get(guid)
        name, names, _ = base.types[str(mid)]
        already = sent.get(guid)
        if note is None:
            entry = {"action": DELETE, "note_type": name, "was": plain(old_fields[0], 200)}
            if not _same(entry, already):
                changes.append(
                    Change(guid, DELETE, entry, _title(old_fields), "You deleted this note.")
                )
            continue
        shape = note_shape(col, note.mid)
        if note.mid != mid or not shape or shape[1] != names:
            skipped.append(guid)
            continue
        fields: dict[str, dict[str, str]] = {}
        for i, (key, old, new) in enumerate(zip(names, old_fields, note.fields)):
            if new != old and new != base.local.get(guid, {}).get(str(i)):
                fields[key] = {"from": old, "to": new}
        had, have = {t.casefold(): t for t in old_tags}, {t.casefold(): t for t in note.tags}
        add = sorted(have[t] for t in have.keys() - had.keys() - PERSONAL_TAGS)
        remove = sorted(had[t] for t in had.keys() - have.keys() - PERSONAL_TAGS)
        if not fields and not add and not remove:
            if already:
                changes.append(
                    Change(
                        guid, WITHDRAW, None, _title(note.fields),
                        "You sent a change to this note earlier, but it now matches the deck.",
                    )
                )
            continue
        entry = {"action": EDIT, "note_type": name}
        if fields:
            entry["fields"] = fields
        if add or remove:
            entry["tags"] = {"add": add, "remove": remove}
        if _same(entry, already):
            continue
        lines = [
            f"<p><b>{html.escape(k)}</b><br>Was: {_show(v['from'])}<br>Now: {_show(v['to'])}</p>"
            for k, v in fields.items()
        ]
        if add:
            lines.append(f"<p>Tags added: {html.escape(', '.join(add))}</p>")
        if remove:
            lines.append(f"<p>Tags removed: {html.escape(', '.join(remove))}</p>")
        media = _new_media(base, [v["to"] for v in fields.values()])
        changes.append(Change(guid, EDIT, entry, _title(note.fields), "".join(lines), media))

    by_name = {t[0]: t for t in base.types.values()}
    ignore = other_guids | set(base.dropped)
    for guid, deck in _guids_in(col, base.decks).items():
        if guid in base.notes or guid in ignore:
            continue
        note = mine[guid]
        shape = note_shape(col, note.mid)
        known = base.types.get(str(note.mid)) or (by_name.get(shape[0]) if shape else None)
        if not shape or not known or shape[1:] != (known[1], known[2]):
            skipped.append(guid)
            continue
        entry = {
            "action": ADD,
            "note_type": known[0],
            "deck": deck,
            "fields": dict(zip(shape[1], note.fields)),
            "tags": sorted(t for t in note.tags if t.casefold() not in PERSONAL_TAGS),
        }
        if _same(entry, sent.get(guid)):
            continue
        detail = "".join(
            f"<p><b>{html.escape(k)}</b><br>{_show(v)}</p>" for k, v in entry["fields"].items() if v
        )
        changes.append(
            Change(guid, ADD, entry, _title(note.fields), detail, _new_media(base, note.fields))
        )

    for guid, entry in sent.items():
        if entry.get("action") == ADD and guid not in mine and guid not in base.notes:
            changes.append(
                Change(
                    guid, WITHDRAW, None, _title(list(entry.get("fields", {}).values())),
                    "You sent this new note earlier, but it's no longer in Anki.",
                )
            )
    return changes, skipped


def _show(text: str) -> str:
    return html.escape(text) or "<i>empty</i>"


def _new_media(base: Base, texts: list[str]) -> list[str]:
    shipped = set(base.media)
    return sorted({n for t in texts for n in media_names(t)} - shipped)


def _guids_in(col: Collection, decks: list[str]) -> dict[str, str]:
    """GUIDs of notes with a card in these decks or their subdecks, and which deck."""
    wanted = {
        d.id: d.name
        for d in col.decks.all_names_and_ids()
        if any(d.name == root or d.name.startswith(root + "::") for root in decks)
    }
    return {
        guid: wanted[did]
        for guid, did in col.db.execute(
            "select n.guid, case when c.odid then c.odid else c.did end "
            "from cards c join notes n on n.id = c.nid order by c.ord desc"
        )
        if did in wanted
    }


def read_media(folder: str, changes: list[Change]) -> tuple[dict[str, bytes], list[str]]:
    """Contents of the new pictures and sounds, and the names that couldn't be read."""
    data: dict[str, bytes] = {}
    missing: list[str] = []
    for name in sorted({n for c in changes for n in c.media}):
        path = os.path.join(folder, name)
        safe = name == os.path.basename(name) and name not in (".", "..") and "\\" not in name
        if safe and os.path.isfile(path) and os.path.getsize(path) <= MAX_MEDIA:
            with open(path, "rb") as f:
                data[name] = f.read()
        else:
            missing.append(name)
    return data, missing


def merge_into(notes: dict[str, dict], changes: list[Change]) -> dict[str, dict]:
    notes = dict(notes)
    for change in changes:
        if change.entry is None:
            notes.pop(change.guid, None)
        else:
            notes[change.guid] = change.entry
    return notes
