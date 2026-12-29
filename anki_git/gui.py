# anki-git: keep Anki decks in step with GitHub. Licence: AGPL-3.0-or-later.
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from html import escape
from typing import Any, Callable, Optional

import aqt
from aqt import gui_hooks, mw
from aqt.operations import CollectionOp, QueryOp
from aqt.qt import (
    QAction,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    Qt,
    QTimer,
    QTreeWidget,
    QTreeWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
    qconnect,
)
from aqt.utils import askUser, showInfo, showWarning, tooltip

from . import edits, github, package
from .edits import Change
from .github import Cancelled, GitHubError, RemoteDeck
from .tokens import Tokens

USER_FILES = os.path.join(os.path.dirname(__file__), "user_files")
BASES = os.path.join(USER_FILES, "versions")
IGNORED = os.path.join(USER_FILES, "ignored.json")
TOKEN_URL = "https://github.com/settings/personal-access-tokens/new"
tokens = Tokens(os.path.join(USER_FILES, "tokens.json"))

_busy = False
_closing = False


@dataclass
class Update:
    repo: str
    deck: RemoteDeck

    @property
    def name(self) -> str:
        return deck_name(self.deck.path)


def deck_name(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0].replace("_", " ")


def make_default(button: QPushButton, *others: QPushButton) -> None:
    """Make Enter press this button, not whichever Qt puts first."""
    for other in others:
        other.setAutoDefault(False)
    button.setDefault(True)
    button.setFocus()


def nothing() -> None:
    pass


# Checking ----------------------------------------------------------------


def check(manual: bool) -> None:
    """Look for new versions of the ticked decks, then for edits to send."""
    global _busy
    if _busy or not mw.col:
        if manual:
            tooltip("anki-git is already busy.")
        return
    col = mw.col
    state = package.load_state(col)
    repos = {r: d["decks"] for r, d in state["repos"].items() if d["decks"]}
    if not repos:
        if manual:
            ManageDialog(mw).open_and_load()
        return
    _busy = True

    def fetch(_: Any) -> tuple[list[Update], list[str]]:
        found, problems = [], []
        for repo, tracked in repos.items():
            try:
                remote = github.read_repo(repo, tokens.get(repo)).decks()
            except GitHubError as exc:
                problems.append(f"{repo}: {exc}")
                continue
            for path, info in tracked.items():
                deck = remote.get(path)
                if not deck:
                    problems.append(f"{repo}: {path} is no longer in the repo.")
                elif deck.sha != info.get("sha") and (
                    manual or deck.sha != info.get("skipped")
                ):
                    found.append(Update(repo, deck))
        return found, problems

    def done(result: tuple[list[Update], list[str]]) -> None:
        global _busy
        _busy = False
        if mw.col is not col:  # the profile was closed meanwhile
            return
        found, problems = result
        if problems:
            text = "anki-git couldn't check everything:\n\n" + "\n".join(problems)
            if manual:
                showWarning(text, title="anki-git")
            else:
                tooltip(escape(text).replace("\n", "<br>"), period=8000)

        def send() -> None:
            if mw.col is col and not problems:
                send_edits("auto" if state["auto_send"] else "ask")

        if not found:
            if manual and not problems:
                tooltip("All your GitHub decks are up to date.")
            send()
        elif not manual and state["auto"]:
            run_updates(found, send)
        else:
            UpdateDialog(mw, found, send).open()

    op = QueryOp(parent=mw, op=fetch, success=done).failure(_failed)
    if manual:
        op = op.with_progress("Checking GitHub…")
    op.without_collection().run_in_background()


def _failed(exc: Exception) -> None:
    global _busy
    _busy = False
    text = str(exc) if isinstance(exc, GitHubError) else f"Unexpected problem: {exc}"
    showWarning(text, title="anki-git")


def find_base(repo: str, sha: Optional[str], size: int = 0) -> Optional[package.Base]:
    """The version of a deck that was last imported. If this computer has no record of
    it, for example because another one imported it, read it from GitHub again."""
    base = package.load_base(BASES, sha)
    if base or not sha:
        return base
    folder = tempfile.mkdtemp(prefix="anki-git-")
    try:
        path = os.path.join(folder, "old.apkg")
        github.download(repo, RemoteDeck("", sha, size), path, tokens.get(repo))
        base = package.inspect(path, os.path.join(folder, "old")).base
        package.save_base(BASES, sha, base)
        return base
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# Updating ----------------------------------------------------------------


def run_updates(updates: list[Update], then: Callable[[], None] = nothing) -> None:
    """Download, check and import each deck in turn, then show one summary."""
    global _busy
    if _busy:
        tooltip("anki-git is already busy.")
        return
    _busy = True
    col = mw.col
    folder = tempfile.mkdtemp(prefix="anki-git-")
    lines: list[str] = []
    review: list[int] = []
    waiting = list(updates)

    def finish() -> None:
        global _busy
        _busy = False
        shutil.rmtree(folder, ignore_errors=True)
        if mw.col is col:
            show_summary(lines, review, then)

    def problem(update: Update, exc: Exception) -> None:
        if isinstance(exc, Cancelled):
            lines.append(f"<b>{escape(update.name)}</b>: cancelled. Nothing was changed.")
            waiting.clear()
        elif isinstance(exc, package.DeckChanged):
            lines.append(
                f"<b>{escape(update.name)}</b>: not imported, because its card fields or "
                f"templates have changed (note type: {escape(str(exc))}). Nothing was "
                "changed. To update it, download the file and use File &gt; Import with "
                "“Merge note types” on and “Update notes” set to Always. "
                "That overwrites your own edits and tags on its notes, so send your "
                "edits first."
            )
        else:
            lines.append(
                f"<b>{escape(update.name)}</b>: not imported. {escape(str(exc))} "
                "Nothing was changed."
            )
        step()

    def step() -> None:
        if not waiting or mw.col is not col:
            finish()
            return
        update = waiting.pop(0)
        path = os.path.join(folder, "deck.apkg")
        known = package.load_state(col)["repos"].get(update.repo, {}).get("decks", {})
        old = known.get(update.deck.path, {}).get("sha")

        def report(done: int, total: int) -> bool:
            def show() -> None:
                mw.progress.update(
                    label=f"Downloading {escape(update.name)}…",
                    value=done // 1024,
                    max=max(total // 1024, 1),
                )

            mw.taskman.run_on_main(show)
            return not mw.progress.want_cancel()

        def fetch(_: Any) -> tuple[package.Shipped, Optional[package.Base]]:
            github.download(
                update.repo, update.deck, path, tokens.get(update.repo), report
            )
            mw.taskman.run_on_main(
                lambda: mw.progress.update(label=f"Checking {escape(update.name)}…")
            )
            shipped = package.inspect(path, os.path.join(folder, "new"))
            try:
                base = find_base(update.repo, old)
            except GitHubError:
                base = None  # merge by date instead, keeping whichever is newer
            return shipped, base

        def fetched(result: tuple[package.Shipped, Optional[package.Base]]) -> None:
            if mw.col is not col:
                finish()
                return
            shipped, base = result

            def compared(conflicts: list[package.Conflict]) -> None:
                if not conflicts:
                    import_deck(update, path, shipped, base, frozenset())
                    return
                dialog = ConflictDialog(mw, update.name, conflicts)

                def answered(accepted: int) -> None:
                    chosen = frozenset(dialog.use_theirs)
                    dialog.deleteLater()
                    if accepted and mw.col is col:
                        import_deck(update, path, shipped, base, chosen)
                        return
                    lines.append(
                        f"<b>{escape(update.name)}</b>: not imported yet. Nothing was changed."
                    )
                    step()

                qconnect(dialog.finished, answered)
                dialog.open()

            QueryOp(
                parent=mw,
                op=lambda c: package.find_conflicts(c, shipped, base),
                success=compared,
            ).failure(lambda exc: problem(update, exc)).run_in_background()

        QueryOp(parent=mw, op=fetch, success=fetched).failure(
            lambda exc: problem(update, exc)
        ).with_progress(f"Downloading {update.name}…").without_collection().run_in_background()

    def import_deck(
        update: Update,
        path: str,
        shipped: package.Shipped,
        base: Optional[package.Base],
        use_theirs: frozenset,
    ) -> None:
        outcome: list[package.Result] = []

        def record(c: Any) -> None:
            state = package.load_state(c)
            decks = state["repos"].setdefault(update.repo, {"decks": {}})["decks"]
            decks[update.deck.path] = {"sha": update.deck.sha}
            package.save_state(c, state, undoable=True)

        def op(c: Any) -> Any:
            package.check_note_types(c, shipped)
            try:
                mw.create_backup_now()
            except Exception as exc:
                raise GitHubError(f"The backup failed ({exc}).") from exc
            log, result = package.install(c, path, shipped, base, record, use_theirs)
            outcome.append(result)
            return log

        def success(_: Any) -> None:
            try:
                package.save_base(BASES, update.deck.sha, shipped.base)
                package.tidy_bases(BASES, _imported_versions(col))
            except OSError:
                pass  # find_base() reads it from GitHub again when it's needed
            result = outcome[0]
            text = f"<b>{escape(update.name)}</b>: {result.new} new, {result.updated} updated."
            if result.kept:
                text += f" Your version was kept on {len(result.kept)}."
            if result.dropped:
                text += f" {len(result.dropped)} are no longer in the repo but were kept."
            review.extend(result.kept + result.dropped)
            lines.append(text)
            # let Anki finish this operation before starting the next one
            QTimer.singleShot(0, step)

        CollectionOp(parent=mw, op=op).success(success).failure(
            lambda exc: problem(update, exc)
        ).run_in_background()

    step()


def _imported_versions(col: Any) -> set[str]:
    repos = package.load_state(col)["repos"].values()
    return {d["sha"] for r in repos for d in r["decks"].values() if d.get("sha")}


# Sending edits --------------------------------------------------------------


@dataclass
class Outgoing:
    repo: str
    path: str
    change: Change

    @property
    def key(self) -> str:
        return f"{self.repo}:{self.path}:{self.change.guid}"

    @property
    def digest(self) -> str:
        text = json.dumps([self.change.kind, self.change.entry], sort_keys=True)
        return hashlib.sha1(text.encode()).hexdigest()[:16]


def _read_ignored() -> dict[str, str]:
    try:
        with open(IGNORED, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _ignore(items: list[Outgoing]) -> None:
    data = _read_ignored()
    data.update({i.key: i.digest for i in items})
    os.makedirs(USER_FILES, exist_ok=True)
    with open(IGNORED, "w", encoding="utf-8") as f:
        json.dump(data, f)


def _read_sent(repo: str, path: str, files: dict[str, tuple[str, int]]) -> dict[str, dict]:
    found = files.get(edits.edits_path(path))
    if not found:
        return {}
    try:
        return edits.parse(github.read_blob(repo, found[0], tokens.get(repo)))
    except ValueError as exc:
        raise GitHubError(f"{edits.edits_path(path)} in {repo} couldn't be read.") from exc


def send_edits(mode: str) -> None:
    """Find edits that GitHub doesn't have yet, and send them.

    mode: "manual" from the menu, "ask" at startup, or "auto" to send without asking."""
    global _busy
    manual = mode == "manual"
    if _busy or not mw.col:
        if manual:
            tooltip("anki-git is already busy.")
        return
    col = mw.col
    repos = package.load_state(col)["repos"]
    targets = [
        (repo, path, deck["sha"])
        for repo, info in repos.items()
        if info.get("send")
        for path, deck in info["decks"].items()
        if deck.get("sha")
    ]
    if not targets:
        if manual:
            showInfo(
                "To send edits, open Repos and decks, choose Repo settings, and tick "
                "“Send my edits to this repo”.",
                title="anki-git",
            )
        return
    _busy = True
    every_sha = {d["sha"] for r in repos.values() for d in r["decks"].values() if d.get("sha")}

    def fetch(_: Any) -> dict[tuple[str, str], tuple[package.Base, dict[str, dict]]]:
        listings = {r: github.read_repo(r, tokens.get(r)).files for r in {t[0] for t in targets}}
        out = {}
        for repo, path, sha in targets:
            base = find_base(repo, sha)
            assert base
            out[repo, path] = base, _read_sent(repo, path, listings[repo])
        return out

    def fetched(known: dict) -> None:
        def compare(c: Any) -> tuple[list[Outgoing], int]:
            guids = {
                sha: set(b.notes) for sha in every_sha if (b := package.load_base(BASES, sha))
            }
            items, skipped = [], 0
            for repo, path, sha in targets:
                base, sent = known[repo, path]
                others = set().union(*(g for s, g in guids.items() if s != sha))
                changes, cannot = edits.find_changes(c, base, sent, others)
                items += [Outgoing(repo, path, x) for x in changes]
                skipped += len(cannot)
            return items, skipped

        QueryOp(parent=mw, op=compare, success=compared).failure(quiet).run_in_background()

    def compared(result: tuple[list[Outgoing], int]) -> None:
        global _busy
        _busy = False
        if mw.col is not col:
            return
        items, skipped = result
        safe = [i for i in items if i.change.kind in (edits.EDIT, edits.ADD)]
        if mode == "auto":
            if safe:
                commit_edits(safe, quiet=True)
            return
        if not manual:
            ignored = _read_ignored()
            items = [
                i
                for i in items
                if ignored.get(i.key) != i.digest and i.change.kind != edits.WITHDRAW
            ]
        if items:
            SendDialog(mw, items, skipped if manual else 0).open()
        elif manual:
            text = "GitHub already has all your edits."
            if skipped:
                text += f" {skipped} notes can't be sent, because their note type isn't in the deck."
            tooltip(text, period=5000)

    def quiet(exc: Exception) -> None:
        if manual:
            _failed(exc)
            return
        global _busy
        _busy = False
        tooltip(f"anki-git couldn't check your edits: {escape(str(exc))}", period=6000)

    op = QueryOp(parent=mw, op=fetch, success=fetched).failure(quiet)
    if manual:
        op = op.with_progress("Looking for your edits…")
    op.without_collection().run_in_background()


def commit_edits(items: list[Outgoing], quiet: bool = False) -> None:
    """One commit for each repo."""
    global _busy
    if _busy:
        tooltip("anki-git is already busy.")
        return
    _busy = True
    media_dir = mw.col.media.dir()

    def push(_: Any) -> list[str]:
        missing: list[str] = []
        for repo in dict.fromkeys(i.repo for i in items):
            token = tokens.get(repo)
            by_deck: dict[str, list[Change]] = {}
            for item in items:
                if item.repo == repo:
                    by_deck.setdefault(item.path, []).append(item.change)
            media = {}
            for path, changes in by_deck.items():
                media[path], lost = edits.read_media(media_dir, changes)
                missing += lost

            def build(files: dict[str, tuple[str, int]]) -> tuple[dict, str]:
                out: dict[str, Optional[bytes]] = {}
                for path, changes in by_deck.items():
                    before = _read_sent(repo, path, files)
                    after = edits.merge_into(before, changes)
                    if after == before:
                        continue
                    out[edits.edits_path(path)] = edits.dump(path, after) if after else None
                    for name, data in media[path].items():
                        out[edits.media_path(path, name)] = data
                count = sum(len(c) for c in by_deck.values())
                names = ", ".join(deck_name(p) for p in by_deck)
                return out, f"Anki: {count} card edit{'' if count == 1 else 's'} ({names})"

            branch = github.read_repo(repo, token).branch
            github.commit(repo, branch, token, build)
        return missing

    def done(missing: list[str]) -> None:
        global _busy
        _busy = False
        count = len(items)
        text = f"Sent {count} edit{'' if count == 1 else 's'} to GitHub."
        if missing:
            showWarning(
                f"{text}\n\nThese files weren't sent, because they're missing or over "
                "20 MB:\n" + "\n".join(missing),
                title="anki-git",
            )
        else:
            tooltip(text)

    def failed(exc: Exception) -> None:
        if not quiet:
            _failed(exc)
            return
        global _busy
        _busy = False
        tooltip(f"anki-git couldn't send your edits: {escape(str(exc))}", period=8000)

    op = QueryOp(parent=mw, op=push, success=done).failure(failed)
    if not quiet:
        op = op.with_progress("Sending your edits…")
    op.without_collection().run_in_background()


class SendDialog(QDialog):
    """The edits that will go to GitHub."""

    silentlyClose = True
    KINDS = {
        edits.EDIT: "Edited",
        edits.ADD: "New",
        edits.DELETE: "Deleted",
        edits.WITHDRAW: "Take back",
    }

    def __init__(self, parent: QWidget, items: list[Outgoing], skipped: int) -> None:
        super().__init__(parent)
        self.items = items
        self.setWindowTitle("anki-git: send my edits")
        self.resize(720, 520)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        top = QLabel(
            "These changes aren't on GitHub yet. Deletions start unticked."
            if any(i.change.kind == edits.DELETE for i in items)
            else "These changes aren't on GitHub yet."
        )
        layout.addWidget(top)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Change", "Note", "Deck"])
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        for item in items:
            change = item.change
            row = QTreeWidgetItem(
                [self.KINDS[change.kind], change.title, deck_name(item.path)]
            )
            row.setFlags(row.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            tick = change.kind in (edits.EDIT, edits.ADD)
            row.setCheckState(0, Qt.CheckState.Checked if tick else Qt.CheckState.Unchecked)
            self.tree.addTopLevelItem(row)
        qconnect(self.tree.currentItemChanged, self.show_detail)
        layout.addWidget(self.tree, 3)
        self.detail = QTextBrowser()
        layout.addWidget(self.detail, 2)
        if skipped:
            note = QLabel(
                f"{skipped} other notes can't be sent, because their note type isn't in the deck."
            )
            note.setWordWrap(True)
            layout.addWidget(note)
        self.ignore = QCheckBox("Don't ask again about the changes I leave unticked")
        layout.addWidget(self.ignore)
        buttons = QDialogButtonBox()
        go = buttons.addButton("Send to GitHub", QDialogButtonBox.ButtonRole.AcceptRole)
        later = buttons.addButton("Later", QDialogButtonBox.ButtonRole.RejectRole)
        qconnect(go.clicked, self.on_send)
        qconnect(later.clicked, self.reject)
        layout.addWidget(buttons)
        make_default(go, later)
        self.tree.setCurrentItem(self.tree.topLevelItem(0))

    def show_detail(self, *_: Any) -> None:
        index = self.tree.indexOfTopLevelItem(self.tree.currentItem())
        self.detail.setHtml(self.items[index].change.detail if index >= 0 else "")

    def on_send(self) -> None:
        chosen, left = [], []
        for i, item in enumerate(self.items):
            ticked = self.tree.topLevelItem(i).checkState(0) == Qt.CheckState.Checked
            (chosen if ticked else left).append(item)
        if self.ignore.isChecked():
            _ignore(left)
        self.accept()
        if chosen:
            commit_edits(chosen)


class ConflictDialog(QDialog):
    """Choose between two versions of each field that was changed on both sides."""

    silentlyClose = True

    def __init__(self, parent: QWidget, deck: str, conflicts: list[package.Conflict]) -> None:
        super().__init__(parent)
        self.deck, self.conflicts, self.at = deck, conflicts, 0
        self.use_theirs: set[tuple[str, int]] = set()
        self.setWindowTitle("anki-git: changed in both places")
        self.resize(720, 400)
        layout = QVBoxLayout(self)
        self.title = QLabel()
        self.title.setWordWrap(True)
        layout.addWidget(self.title)
        row = QHBoxLayout()
        self.views = []
        for heading in ("Yours", "GitHub's"):
            column = QVBoxLayout()
            column.addWidget(QLabel(f"<b>{heading}</b>"))
            view = QTextBrowser()
            self.views.append(view)
            column.addWidget(view)
            row.addLayout(column)
        layout.addLayout(row)
        self.rest = QCheckBox("Do the same for the rest")
        self.rest.setVisible(len(conflicts) > 1)
        layout.addWidget(self.rest)
        buttons = QDialogButtonBox()
        mine = buttons.addButton("Keep mine", QDialogButtonBox.ButtonRole.ActionRole)
        theirs = buttons.addButton("Use GitHub's", QDialogButtonBox.ButtonRole.ActionRole)
        later = buttons.addButton("Decide later", QDialogButtonBox.ButtonRole.RejectRole)
        later.setToolTip("Leave this deck as it is for now")
        qconnect(mine.clicked, lambda: self.choose(False))
        qconnect(theirs.clicked, lambda: self.choose(True))
        qconnect(later.clicked, self.reject)
        layout.addWidget(buttons)
        make_default(mine, theirs, later)
        self.show_current()

    def show_current(self) -> None:
        c = self.conflicts[self.at]
        self.title.setText(
            f"{escape(self.deck)}: you and GitHub both changed the <b>{escape(c.name)}</b> "
            f"field of this note. ({self.at + 1} of {len(self.conflicts)})"
        )
        self.views[0].setPlainText(c.mine)
        self.views[1].setPlainText(c.theirs)

    def choose(self, theirs: bool) -> None:
        count = len(self.conflicts) - self.at if self.rest.isChecked() else 1
        for c in self.conflicts[self.at : self.at + count]:
            if theirs:
                self.use_theirs.add((c.guid, c.index))
        self.at += count
        if self.at >= len(self.conflicts):
            self.accept()
        else:
            self.show_current()


def show_summary(lines: list[str], review: list[int], then: Callable[[], None]) -> None:
    if not lines:
        then()
        return
    box = QMessageBox(mw)
    box.setWindowTitle("anki-git")
    box.setTextFormat(Qt.TextFormat.RichText)
    box.setText("<p>" + "</p><p>".join(lines) + "</p>")
    box.addButton(QMessageBox.StandardButton.Ok)
    if review:
        show = box.addButton("Show these notes", QMessageBox.ButtonRole.ActionRole)
        qconnect(
            show.clicked,
            lambda: aqt.dialogs.open(
                "Browser", mw, search=("nid:" + ",".join(map(str, review)),)
            ),
        )
    box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    qconnect(box.finished, lambda _: QTimer.singleShot(0, then))
    box.open()


class UpdateDialog(QDialog):
    """Which of the changed decks to import."""

    silentlyClose = True

    def __init__(
        self, parent: QWidget, updates: list[Update], then: Callable[[], None] = nothing
    ) -> None:
        super().__init__(parent)
        self.updates, self.then = updates, then
        self.setWindowTitle("anki-git")
        self.setMinimumWidth(420)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        one = len(updates) == 1
        layout.addWidget(
            QLabel("A deck update is available:" if one else "Deck updates are available:")
        )
        self.list = QListWidget()
        for update in updates:
            size = max(update.deck.size / 1024 / 1024, 0.1)
            item = QListWidgetItem(f"{update.name}  ({size:.1f} MB, {update.repo})")
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.list.addItem(item)
        self.list.setFixedHeight(min(28 * len(updates) + 12, 180))
        layout.addWidget(self.list)
        note = QLabel("Your review history and your own edits are kept, and your collection is backed up first.")
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox()
        go = buttons.addButton("Import now", QDialogButtonBox.ButtonRole.AcceptRole)
        later = buttons.addButton("Later", QDialogButtonBox.ButtonRole.RejectRole)
        later.setToolTip("Ask again next time Anki starts")
        skip = buttons.addButton("Skip this version", QDialogButtonBox.ButtonRole.ActionRole)
        skip.setToolTip("Don't ask about the ticked decks again until they next change")
        qconnect(go.clicked, self.on_import)
        qconnect(later.clicked, self.reject)
        qconnect(self.rejected, lambda: QTimer.singleShot(0, then))
        qconnect(skip.clicked, self.on_skip)
        layout.addWidget(buttons)
        make_default(go, later, skip)

    def ticked(self) -> list[Update]:
        return [
            u
            for i, u in enumerate(self.updates)
            if self.list.item(i).checkState() == Qt.CheckState.Checked
        ]

    def on_import(self) -> None:
        chosen = self.ticked()
        self.accept()
        if chosen:
            run_updates(chosen, self.then)
        else:
            self.then()

    def on_skip(self) -> None:
        state = package.load_state(mw.col)
        for update in self.ticked():
            info = state["repos"].get(update.repo, {}).get("decks", {}).get(update.deck.path)
            if info is not None:
                info["skipped"] = update.deck.sha
        package.save_state(mw.col, state)
        self.accept()
        self.then()


# Choosing repos and decks --------------------------------------------------


class RepoDialog(QDialog):
    """Setup for one repo: its name, token, and whether edits go back to it."""

    def __init__(
        self, parent: QWidget, repo: str = "", send: bool = False, has_token: bool = False
    ) -> None:
        super().__init__(parent)
        self.has_token = has_token
        self.setWindowTitle("Repo settings" if repo else "Add a GitHub repo")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.repo = QLineEdit(repo)
        self.repo.setPlaceholderText("owner/name or a github.com link")
        self.repo.setReadOnly(bool(repo))
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Repo", self.repo)
        form.addRow("GitHub token", self.token)
        layout.addLayout(form)
        self.send = QCheckBox("Send my edits to this repo")
        self.send.setChecked(send)
        qconnect(self.send.toggled, self.explain)
        layout.addWidget(self.send)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setOpenExternalLinks(True)
        self.hint.setMinimumHeight(110)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self.hint)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        qconnect(buttons.accepted, self.accept)
        qconnect(buttons.rejected, self.reject)
        layout.addWidget(buttons)
        self.explain()

    def explain(self, *_: Any) -> None:
        send = self.send.isChecked()
        if self.has_token:
            self.token.setPlaceholderText("Saved. Leave empty to keep it")
        else:
            self.token.setPlaceholderText(
                "Needed to send edits" if send else "Only needed for a private repo"
            )
        need = "Read and write" if send else "Read-only"
        text = (
            f'<a href="{TOKEN_URL}">Create a fine-grained token</a> with access to this '
            f"repo only and the permission <b>Contents: {need}</b>. It's stored "
            "unencrypted on this computer, sent only to GitHub, and never synced to AnkiWeb."
        )
        if send:
            text += (
                " Anyone with a read-and-write token can change every file in the repo, so "
                "use this only for your own repos."
            )
        self.hint.setText(text)


class ManageDialog(QDialog):
    """Repos, the decks in each, and settings."""

    silentlyClose = True

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.col = mw.col
        self.state = package.load_state(mw.col)
        self.decks: dict[str, list[RemoteDeck]] = {}
        self.errors: dict[str, str] = {}
        self.setWindowTitle("anki-git: repos and decks")
        self.resize(680, 440)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Tick the decks you want kept up to date."))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Deck", "File", "Status"])
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        qconnect(self.tree.itemChanged, self.on_ticked)
        qconnect(self.tree.itemSelectionChanged, self.refresh_buttons)
        layout.addWidget(self.tree)
        row = QHBoxLayout()
        self.add = QPushButton("Add repo…")
        self.token = QPushButton("Repo settings…")
        self.remove = QPushButton("Remove repo")
        for button, action in (
            (self.add, self.on_add),
            (self.token, self.on_token),
            (self.remove, self.on_remove),
        ):
            button.setAutoDefault(False)
            qconnect(button.clicked, action)
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        self.startup = QCheckBox("Check for updates when Anki starts")
        self.startup.setChecked(self.state["startup"])
        self.auto = QCheckBox("Import updates found at startup without asking")
        self.auto.setChecked(self.state["auto"])
        self.auto.setEnabled(self.state["startup"])
        qconnect(self.startup.toggled, self.auto.setEnabled)
        self.auto_send = QCheckBox(
            "Send my edits without asking, when Anki starts and after each sync"
        )
        self.auto_send.setToolTip("Deletions are never sent without asking")
        self.auto_send.setChecked(self.state["auto_send"])
        layout.addWidget(self.startup)
        layout.addWidget(self.auto)
        layout.addWidget(self.auto_send)
        buttons = QDialogButtonBox()
        save = buttons.addButton("Save and check now", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel = buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        qconnect(buttons.accepted, self.on_save)
        qconnect(buttons.rejected, self.reject)
        layout.addWidget(buttons)
        make_default(save, cancel)
        self.fill()

    def open_and_load(self) -> None:
        self.open()
        if self.state["repos"]:
            self.load(list(self.state["repos"]))
        else:
            self.on_add()

    def load(self, repos: list[str], then: Optional[Callable[[], None]] = None) -> None:
        def fetch(_: Any) -> dict[str, Any]:
            out: dict[str, Any] = {}
            for repo in repos:
                try:
                    out[repo] = list(github.read_repo(repo, tokens.get(repo)).decks().values())
                except GitHubError as exc:
                    out[repo] = exc
            return out

        def done(out: dict[str, Any]) -> None:
            for repo, value in out.items():
                self.decks.pop(repo, None)
                self.errors.pop(repo, None)
                if isinstance(value, GitHubError):
                    self.errors[repo] = str(value)
                else:
                    self.decks[repo] = value
            self.fill()
            if then:
                then()

        QueryOp(parent=self, op=fetch, success=done).with_progress(
            "Reading GitHub…"
        ).without_collection().run_in_background()

    def fill(self) -> None:
        self.tree.blockSignals(True)
        self.tree.clear()
        for repo, info in self.state["repos"].items():
            mode = "Gets updates and sends your edits" if info.get("send") else "Gets updates"
            top = QTreeWidgetItem([repo, mode, self.errors.get(repo, "")])
            top.setToolTip(2, self.errors.get(repo, ""))
            top.setData(0, Qt.ItemDataRole.UserRole, repo)
            self.tree.addTopLevelItem(top)
            tracked = info["decks"]
            remote = {d.path: d for d in self.decks.get(repo, [])}
            for path in sorted(set(remote) | set(tracked), key=str.lower):
                have, deck = tracked.get(path, {}), remote.get(path)
                if not have.get("sha"):
                    status = "Not imported yet" if path in tracked else ""
                elif deck:
                    status = "Up to date" if deck.sha == have["sha"] else "Update available"
                else:
                    status = ""
                if repo in self.decks and not deck:
                    status = "No longer in the repo"
                item = QTreeWidgetItem([deck_name(path), path, status])
                item.setToolTip(1, path)
                item.setData(0, Qt.ItemDataRole.UserRole, repo)
                item.setData(1, Qt.ItemDataRole.UserRole, path)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(
                    0,
                    Qt.CheckState.Checked if path in tracked else Qt.CheckState.Unchecked,
                )
                top.addChild(item)
            if repo in self.decks and not remote and not tracked:
                top.setText(2, "No .apkg files found")
            top.setExpanded(True)
        self.tree.blockSignals(False)
        self.refresh_buttons()

    def on_ticked(self, item: QTreeWidgetItem, _column: int) -> None:
        path = item.data(1, Qt.ItemDataRole.UserRole)
        if not path:
            return
        decks = self.state["repos"][item.data(0, Qt.ItemDataRole.UserRole)]["decks"]
        if item.checkState(0) == Qt.CheckState.Checked:
            saved = package.load_state(self.col)["repos"]
            repo = item.data(0, Qt.ItemDataRole.UserRole)
            # ticking a deck again remembers the version already imported
            decks.setdefault(path, saved.get(repo, {}).get("decks", {}).get(path, {}))
            if not decks[path].get("sha"):
                item.setText(2, "Not imported yet")
        else:
            decks.pop(path, None)
            if item.text(2) == "Not imported yet":
                item.setText(2, "")

    def selected(self) -> str:
        items = self.tree.selectedItems()
        if items:
            return items[0].data(0, Qt.ItemDataRole.UserRole)
        repos = list(self.state["repos"])
        return repos[0] if len(repos) == 1 else ""

    def refresh_buttons(self) -> None:
        self.token.setEnabled(bool(self.selected()))
        self.remove.setEnabled(bool(self.selected()))

    def on_add(self) -> None:
        dialog = RepoDialog(self)
        if not dialog.exec():
            return
        try:
            repo = github.parse_repo(dialog.repo.text())
        except GitHubError as exc:
            showWarning(str(exc), parent=self, title="anki-git")
            return
        if repo.lower() in (r.lower() for r in self.state["repos"]):
            showInfo("That repo is already in the list.", parent=self, title="anki-git")
            return
        tokens.set(repo, dialog.token.text().strip())
        self.state["repos"][repo] = {"decks": {}, "send": False}

        def loaded() -> None:
            if error := self.errors.pop(repo, None):
                del self.state["repos"][repo]
                tokens.set(repo, "")
                self.fill()
                showWarning(error, parent=self, title="anki-git")
            elif dialog.send.isChecked():
                self.allow_sending(repo)

        self.load([repo], loaded)

    def allow_sending(self, repo: str) -> None:
        """Turn sending on once GitHub confirms that the token can write."""

        def done(_: Any) -> None:
            self.state["repos"][repo]["send"] = True
            self.fill()

        def failed(exc: Exception) -> None:
            self.fill()
            showWarning(
                f"{exc}\n\nUpdates still work, but your edits won't be sent. You can "
                "change the token in Repo settings.",
                parent=self,
                title="anki-git",
            )

        QueryOp(
            parent=self,
            op=lambda _: github.check_can_write(repo, tokens.get(repo)),
            success=done,
        ).failure(failed).with_progress("Checking the token…").without_collection().run_in_background()

    def on_token(self) -> None:
        repo = self.selected()
        if not repo:
            return
        info = self.state["repos"][repo]
        dialog = RepoDialog(self, repo, info.get("send", False), bool(tokens.get(repo)))
        if not dialog.exec():
            return
        if token := dialog.token.text().strip():
            tokens.set(repo, token)
        info["send"] = False
        self.load([repo], lambda: dialog.send.isChecked() and self.allow_sending(repo))

    def reject(self) -> None:
        # Forget the token of a repo that was added and then cancelled
        saved = package.load_state(self.col)["repos"] if mw.col is self.col else {}
        for repo in self.state["repos"]:
            if mw.col is self.col and repo not in saved:
                tokens.set(repo, "")
        super().reject()

    def on_remove(self) -> None:
        repo = self.selected()
        if repo and askUser(
            f"Stop following {repo}? Its cards stay in Anki.", parent=self, title="anki-git"
        ):
            del self.state["repos"][repo]
            self.fill()

    def on_save(self) -> None:
        old = package.load_state(self.col)["repos"]
        for repo in old:
            if repo not in self.state["repos"]:
                tokens.set(repo, "")
        self.state["startup"] = self.startup.isChecked()
        self.state["auto"] = self.auto.isChecked()
        self.state["auto_send"] = self.auto_send.isChecked()
        package.save_state(self.col, self.state)
        self.accept()
        if any(r["decks"] for r in self.state["repos"].values()):
            check(manual=True)


# Startup -----------------------------------------------------------------


_started = False


def _startup_check() -> None:
    global _started
    _started = True
    if not mw.col:
        return
    state = package.load_state(mw.col)
    if state["startup"]:
        check(manual=False)
    elif state["auto_send"]:
        send_edits("auto")


def _on_profile_open() -> None:
    """Check after Anki's own startup sync, so updates land on current cards."""
    global _started, _closing
    _started = _closing = False
    if not mw.can_auto_sync():
        # single_shot waits for progress windows, such as a sync, to close
        mw.progress.single_shot(1500, _startup_check, True)


def _on_sync() -> None:
    if _closing:
        return
    if not _started:
        mw.progress.single_shot(1500, _startup_check, True)
    elif mw.col and package.load_state(mw.col)["auto_send"]:
        mw.progress.single_shot(1500, lambda: send_edits("auto"), True)


def _on_profile_close() -> None:
    global _closing
    _closing = True


def setup() -> None:
    menu = QMenu("anki-git", mw)
    manage = QAction("Repos and decks…", mw)
    qconnect(manage.triggered, lambda: ManageDialog(mw).open_and_load())
    now = QAction("Check for updates now", mw)
    qconnect(now.triggered, lambda: check(manual=True))
    menu.addAction(manage)
    menu.addAction(now)
    send = QAction("Send my edits…", mw)
    qconnect(send.triggered, lambda: send_edits("manual"))
    menu.addAction(send)
    mw.form.menuTools.addMenu(menu)
    mw.addonManager.setConfigAction(
        __name__.split(".")[0], lambda: ManageDialog(mw).open_and_load()
    )
    gui_hooks.profile_did_open.append(_on_profile_open)
    gui_hooks.sync_did_finish.append(_on_sync)
    gui_hooks.profile_will_close.append(_on_profile_close)
