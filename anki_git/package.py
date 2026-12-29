# anki-git: keep Anki decks in step with GitHub. Licence: AGPL-3.0-or-later.
"""Read a downloaded .apkg, merge it with the user's own changes, and import it safely.

Uses only the `anki` library, not the desktop interface."""
from __future__ import annotations

import gzip
import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, NamedTuple, Optional

from anki.collection import (
    Collection,
    ImportAnkiPackageOptions,
    ImportAnkiPackageRequest,
    ImportLogWithChanges,
)
from anki.errors import NotFoundError

CONFIG_KEY = "ankiGit"


class DeckChanged(Exception):
    """The deck's note types no longer match the collection's."""


@dataclass
class Note:
    id: int
    mid: int
    mod: int
    tags: list[str]
    fields: list[str]


@dataclass
class Base:
    """A version of a deck as the repo had it. Local changes are measured against it."""

    notes: dict[str, list]  # guid: [note type id, fields, tags]
    types: dict[str, list]  # note type id: [name, fields, templates]
    decks: list[str]  # the deck or decks everything sits under
    media: list[str]
    dropped: list[str] = field(default_factory=list)  # removed from the repo, kept here
    # Fields that Anki itself altered while importing, by guid and field number. It
    # renames a picture whose name is taken, which mustn't look like the user's edit.
    local: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass
class Shipped:
    """A downloaded deck, unpacked."""

    notes: dict[str, Note]
    base: Base
    media_dir: str


class Conflict(NamedTuple):
    """The user and the repo changed the same field differently."""

    guid: str
    index: int
    name: str
    mine: str
    theirs: str


@dataclass
class Result:
    new: int = 0
    updated: int = 0
    kept: list[int] = field(default_factory=list)  # the user's version was kept
    dropped: list[int] = field(default_factory=list)  # no longer in the repo


def _request(path: str) -> ImportAnkiPackageRequest:
    # update_notes stays at Anki's default: replace a note only if the file's is newer
    return ImportAnkiPackageRequest(
        package_path=path,
        options=ImportAnkiPackageOptions(
            merge_notetypes=False, with_scheduling=False, with_deck_configs=False
        ),
    )


def all_notes(col: Collection) -> dict[str, Note]:
    return {
        guid: Note(nid, mid, mod, tags.split(), flds.split("\x1f"))
        for guid, nid, mid, mod, tags, flds in col.db.execute(
            "select guid, id, mid, mod, tags, flds from notes"
        )
    }


def note_shape(col: Collection, mid: int) -> Optional[tuple[str, list[str], list[str]]]:
    # Not col.models.get(), whose cache can be out of date after an import
    try:
        nt = json.loads(col._backend.get_notetype_legacy(mid))
    except NotFoundError:
        return None
    return nt["name"], [f["name"] for f in nt["flds"]], [t["name"] for t in nt["tmpls"]]


def _roots(names: list[str]) -> list[str]:
    """The deepest deck that holds all of these, or their top-level decks."""
    parts = [n.split("::") for n in names]
    common = os.path.commonprefix(parts) if parts else []
    return ["::".join(common)] if common else sorted({p[0] for p in parts})


def inspect(path: str, folder: str) -> Shipped:
    """Unpack the deck by importing it into a throwaway collection in `folder`."""
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    col = Collection(os.path.join(folder, "check.anki2"))
    try:
        col.import_anki_package(_request(path))
        notes = all_notes(col)
        types = {str(m): list(note_shape(col, m) or ()) for m in {n.mid for n in notes.values()}}
        used = [r[0] for r in col.db.execute("select distinct did from cards")]
        decks = _roots([col.decks.name(d) for d in used])
        media_dir = col.media.dir()
    finally:
        col.close()
    media = sorted(os.listdir(media_dir)) if os.path.isdir(media_dir) else []
    packed = {g: [n.mid, n.fields, n.tags] for g, n in notes.items()}
    return Shipped(notes, Base(packed, types, decks, media), media_dir)


def check_note_types(col: Collection, shipped: Shipped) -> None:
    """Raise if importing would skip existing notes or duplicate a note type."""
    types = shipped.base.types
    changed = {
        name
        for mid, (name, fields, templates) in types.items()
        if (mine := note_shape(col, int(mid))) and mine[1:] != (fields, templates)
    }
    mids = {g: m for g, m in col.db.execute("select guid, mid from notes")}
    changed |= {
        types[str(n.mid)][0]
        for g, n in shipped.notes.items()
        if g in mids and mids[g] != n.mid
    }
    if changed:
        raise DeckChanged(", ".join(sorted(changed)))


def _unchanged(base: Base, guid: str, index: int, text: str) -> bool:
    return text == base.notes[guid][1][index] or text == base.local.get(guid, {}).get(str(index))


def find_conflicts(col: Collection, shipped: Shipped, base: Optional[Base]) -> list[Conflict]:
    if not base:
        return []
    mine = all_notes(col)
    out = []
    for guid, theirs in shipped.notes.items():
        note, old = mine.get(guid), base.notes.get(guid)
        if not note or not old or not len(note.fields) == len(theirs.fields) == len(old[1]):
            continue
        names = shipped.base.types[str(theirs.mid)][1]
        for i, (a, b) in enumerate(zip(note.fields, theirs.fields)):
            if a != b and b != old[1][i] and not _unchanged(base, guid, i, a):
                out.append(Conflict(guid, i, names[i], a, b))
    return out


def _merge_tags(mine: list[str], theirs: list[str], old: Optional[list[str]]) -> list[str]:
    """The repo's tags, plus those the user added, minus those the user removed.

    With no record of the previous version, every existing tag is kept."""
    have = {t.casefold() for t in mine}
    before = {t.casefold() for t in old or []}
    out = [t for t in theirs if t.casefold() not in before or t.casefold() in have]
    seen = {t.casefold() for t in out}
    # a tag that was in the old version and isn't in the new one was removed by the repo
    return out + [t for t in mine if t.casefold() not in seen | before]


def install(
    col: Collection,
    path: str,
    shipped: Shipped,
    base: Optional[Base],
    record: Callable[[Collection], None],
    use_theirs: frozenset[tuple[str, int]] = frozenset(),
) -> tuple[ImportLogWithChanges, Result]:
    """Import the deck as one undo step, keeping what the user changed.

    `base` is the version imported before, if known. Where the user and the repo changed
    the same field, the user's text stays unless `use_theirs` has (guid, field number).
    `record` saves the new version in the collection's own config, so undoing the
    import, or restoring a backup, also makes the update available again."""
    check_note_types(col, shipped)
    before = all_notes(col)
    result = Result()
    if base:
        gone = [g for g in base.notes if g not in shipped.notes and g in before]
        result.dropped = [before[g].id for g in gone]
        still = [g for g in base.dropped if g in before and g not in shipped.notes]
        shipped.base.dropped = sorted({*gone, *still})

    # One undo step covers everything below, and is used to roll back on failure
    step = col.add_custom_undo_entry("Update from GitHub")
    try:
        log = col.import_anki_package(_request(path))
        after = all_notes(col)
        rewrite, unwanted = [], []
        for guid, theirs in shipped.notes.items():
            now = after.get(guid)
            if not now:
                continue
            mine = before.get(guid)
            old = base.notes.get(guid) if base else None
            if old and mine and not len(old[1]) == len(mine.fields) == len(theirs.fields):
                old = None  # the note type changed since, so fields can't be compared
            if not mine:
                if old:
                    unwanted.append(now.id)  # the user deleted it: don't bring it back
                else:
                    _note_renames(shipped, guid, theirs, now.fields)
                continue
            imported = theirs.mod > mine.mod
            fields, tags = list(now.fields), now.tags
            if old:
                for i, text in enumerate(mine.fields):
                    if _unchanged(base, guid, i, text) or (guid, i) in use_theirs:
                        if theirs.fields[i] == old[1][i] and _unchanged(base, guid, i, text):
                            fields[i] = text  # neither side changed it
                        elif not imported:
                            fields[i] = _with_media(col, shipped, theirs.fields[i])
                        _note_renames(shipped, guid, theirs, fields, i)
                    else:
                        fields[i] = text
                        if text != theirs.fields[i] and theirs.fields[i] != old[1][i]:
                            result.kept.append(mine.id)
                tags = _merge_tags(mine.tags, theirs.tags, old[2])
            elif imported:
                tags = _merge_tags(mine.tags, theirs.tags, None)
                _note_renames(shipped, guid, theirs, now.fields)
            elif mine.fields != theirs.fields:
                result.kept.append(mine.id)
            same_tags = {t.casefold() for t in tags} == {t.casefold() for t in now.tags}
            if fields != now.fields or not same_tags:
                note = col.get_note(now.id)  # type: ignore[arg-type]
                note.fields, note.tags = fields, tags
                rewrite.append(note)
            if fields != mine.fields or {t.casefold() for t in tags} != {
                t.casefold() for t in mine.tags
            }:
                result.updated += 1
        result.new = sum(g not in before for g in after) - len(unwanted)
        result.kept = list(dict.fromkeys(result.kept))
        if rewrite:
            col.update_notes(rewrite)
        if unwanted:
            col.remove_notes(unwanted)  # type: ignore[arg-type]
        record(col)
    except Exception:
        col.merge_undo_entries(step)
        col.undo()
        raise
    log.changes.MergeFrom(col.merge_undo_entries(step))
    return log, result


def _note_renames(
    shipped: Shipped, guid: str, theirs: Note, stored: list[str], only: Optional[int] = None
) -> None:
    for i, text in enumerate(theirs.fields):
        if (only is None or only == i) and stored[i] != text:
            shipped.base.local.setdefault(guid, {})[str(i)] = stored[i]


def _with_media(col: Collection, shipped: Shipped, text: str) -> str:
    """Copy the pictures a field needs. Anki does this only for notes it updates."""
    from .edits import media_names

    for name in media_names(text):
        source = os.path.join(shipped.media_dir, name)
        if name in shipped.base.media and os.path.isfile(source):
            with open(source, "rb") as f:
                stored = col.media.write_data(name, f.read())
            if stored != name:
                text = text.replace(name, stored)
    return text


# Records -----------------------------------------------------------------


def load_state(col: Collection) -> dict[str, Any]:
    state = col.get_config(CONFIG_KEY, None)
    state = state if isinstance(state, dict) else {}
    return {
        "repos": state.get("repos") or {},
        "startup": state.get("startup", True),
        "auto": state.get("auto", False),
        "auto_send": state.get("auto_send", False),
    }


def save_state(col: Collection, state: dict[str, Any], undoable: bool = False) -> None:
    col.set_config(CONFIG_KEY, state, undoable=undoable)


def save_base(folder: str, sha: str, base: Base) -> None:
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, f"{sha}.json.gz")
    with gzip.open(target + ".tmp", "wt", encoding="utf-8", compresslevel=5) as out:
        json.dump({"v": 2, **asdict(base)}, out, ensure_ascii=False)
    os.replace(target + ".tmp", target)


def load_base(folder: str, sha: Optional[str]) -> Optional[Base]:
    if not sha:
        return None
    try:
        with gzip.open(os.path.join(folder, f"{sha}.json.gz"), "rt", encoding="utf-8") as f:
            data = json.load(f)
        if data.pop("v", None) != 2:  # version 1 kept too little to compare text
            return None
        return Base(**data)
    except (OSError, EOFError, ValueError, TypeError, AttributeError):
        return None


def tidy_bases(folder: str, keep: set[str]) -> None:
    """Drop records of versions no profile has used for a while, keeping the newest few."""
    try:
        files = [os.path.join(folder, f) for f in os.listdir(folder)]
        files.sort(key=os.path.getmtime, reverse=True)
        for path in files[12:]:
            if os.path.basename(path).split(".")[0] not in keep:
                os.unlink(path)
    except OSError:
        pass
