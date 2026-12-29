#!/usr/bin/env python3
# anki-git: keep Anki decks in step with GitHub. Licence: AGPL-3.0-or-later.
"""Add the edits that anki-git sent from Anki to a deck's .apkg.

    pip install anki
    python apply_edits.py path/to/Deck.apkg

Reads local-edits/Deck.json beside the deck, changes the deck, and removes the edits it
has added. An edit whose text has since changed in the deck is left in the file and listed.

Or call apply(col, deck_path) on a collection that already holds the deck, then finish()
once the new .apkg is safely in place."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

from anki.collection import (
    Collection,
    DeckIdLimit,
    ExportAnkiPackageOptions,
    ImportAnkiPackageOptions,
    ImportAnkiPackageRequest,
)


def _paths(deck_path: str) -> tuple[str, str]:
    folder, name = os.path.split(os.path.abspath(deck_path))
    edits = os.path.join(folder, "local-edits")
    return os.path.join(edits, os.path.splitext(name)[0] + ".json"), os.path.join(edits, "media")


def apply(col: Collection, deck_path: str) -> tuple[list[str], dict[str, str]]:
    """Returns the GUIDs dealt with, and {guid: reason} for edits that need a person."""
    path, media = _paths(deck_path)
    if not os.path.exists(path):
        return [], {}
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if doc.get("format") != 1:
        raise SystemExit(f"{path}: unknown format")
    done: list[str] = []
    problems: dict[str, str] = {}
    for guid, entry in doc["notes"].items():
        problem = _apply_one(col, guid, entry, media)
        if problem:
            problems[guid] = problem
        else:
            done.append(guid)
    return done, problems


def _apply_one(col: Collection, guid: str, entry: dict, media: str) -> str:
    nid = col.db.scalar("select id from notes where guid = ?", guid)
    action = entry.get("action")
    if action == "delete":
        if nid:
            col.remove_notes([nid])
        return ""
    if action == "add" and not nid:
        kind = col.models.by_name(entry["note_type"])
        if not kind:
            return f"the deck has no note type called {entry['note_type']}"
        note = col.new_note(kind)
        if set(entry["fields"]) - set(note.keys()):
            return "its fields don't match the note type"
        note.guid = guid
        for name, text in entry["fields"].items():
            note[name] = _media(col, text, media)
        note.tags = list(entry.get("tags", []))
        col.add_note(note, col.decks.id(entry["deck"]))
        return ""
    if action not in ("edit", "add"):
        return f"unknown action {action}"
    if not nid:
        return "the note is no longer in the deck"
    note = col.get_note(nid)
    fields = entry.get("fields", {})
    for name, change in fields.items():
        if name not in note:
            return f"the note has no field called {name}"
        if action == "edit" and note[name] not in (change["from"], change["to"]):
            return f"the deck's {name} field has changed since this edit was made"
    for name, change in fields.items():
        text = change["to"] if action == "edit" else change
        if note[name] != text:
            note[name] = _media(col, text, media)
    tags = entry.get("tags", {})
    if action == "add":
        note.tags = list(tags)
    else:
        remove = {t.casefold() for t in tags.get("remove", [])}
        note.tags = [t for t in note.tags if t.casefold() not in remove]
        have = {t.casefold() for t in note.tags}
        note.tags += [t for t in tags.get("add", []) if t.casefold() not in have]
    col.update_note(note)
    return ""


def already_in(col: Collection, deck_path: str) -> list[str]:
    """GUIDs of the edits that this deck already contains."""
    path, _ = _paths(deck_path)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        notes = json.load(f)["notes"]
    held = []
    for guid, entry in notes.items():
        nid = col.db.scalar("select id from notes where guid = ?", guid)
        if not nid or entry["action"] == "delete":
            if not nid and entry["action"] == "delete":
                held.append(guid)
            continue
        note = col.get_note(nid)
        want = {k: v["to"] if isinstance(v, dict) else v for k, v in entry.get("fields", {}).items()}
        tags = entry.get("tags", {})
        add, remove = (tags.get("add", []), tags.get("remove", [])) if isinstance(tags, dict) else (tags, [])
        have = {t.casefold() for t in note.tags}
        if (
            all(k in note and note[k] == v for k, v in want.items())
            and all(t.casefold() in have for t in add)
            and not any(t.casefold() in have for t in remove)
        ):
            held.append(guid)
    return held


def _media(col: Collection, text: str, folder: str) -> str:
    """Add the pictures and sounds that came with the edit."""
    if not os.path.isdir(folder):
        return text
    for name in os.listdir(folder):
        if name in text or name.replace("&", "&amp;") in text or name.replace(" ", "%20") in text:
            with open(os.path.join(folder, name), "rb") as f:
                stored = col.media.write_data(name, f.read())
            if stored != name:
                text = text.replace(name, stored)
    return text


def finish(deck_path: str, done: list[str]) -> None:
    """Remove the edits that are now in the deck, and any media only they used."""
    path, media = _paths(deck_path)
    if not done or not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    for guid in done:
        doc["notes"].pop(guid, None)
    if doc["notes"]:
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(doc, ensure_ascii=False, indent=1) + "\n")
    else:
        os.unlink(path)
    folder = os.path.dirname(path)
    left = ""
    for name in os.listdir(folder):
        if name.endswith(".json"):
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                left += f.read()
    if os.path.isdir(media):
        for name in os.listdir(media):
            if name not in left and json.dumps(name)[1:-1] not in left:
                os.unlink(os.path.join(media, name))


def _load(col: Collection, path: str) -> None:
    col.import_anki_package(
        ImportAnkiPackageRequest(package_path=path, options=ImportAnkiPackageOptions())
    )


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    deck = os.path.abspath(sys.argv[1])
    with tempfile.TemporaryDirectory() as tmp:
        col = Collection(os.path.join(tmp, "work.anki2"))
        _load(col, deck)
        done, problems = apply(col, deck)
        if done:
            names = [col.decks.name(r[0]) for r in col.db.execute("select distinct did from cards")]
            tops = sorted({n.split("::")[0] for n in names})
            out = os.path.join(tmp, "new.apkg")
            col.export_anki_package(
                out_path=out,
                limit=DeckIdLimit(col.decks.id(tops[0])) if len(tops) == 1 else None,
                options=ExportAnkiPackageOptions(
                    with_scheduling=False, with_deck_configs=False, with_media=True, legacy=True
                ),
            )
            count = col.note_count()
        col.close()
        if done:
            check = Collection(os.path.join(tmp, "check.anki2"))
            _load(check, out)
            exported = check.note_count()
            check.close()
            if exported != count:
                raise SystemExit(f"Stopped: {exported} of {count} notes exported. Deck unchanged.")
            shutil.copyfile(out, deck)
            finish(deck, done)
    print(f"{len(done)} edits added to {os.path.basename(deck)}")
    for guid, reason in problems.items():
        print(f"  left in the file: {guid}: {reason}")


if __name__ == "__main__":
    main()
