import json, os, shutil
import pytest
import apply_edits
from anki.collection import (Collection, DeckIdLimit, ExportAnkiPackageOptions,
                             ImportAnkiPackageOptions, ImportAnkiPackageRequest)
from anki_git import edits, package

PNG = b"\x89PNG one"


class World:
    """The repo's collection, its .apkg on disk, and the user's collection."""

    def __init__(self, tmp):
        self.tmp, self.n, self.base = tmp, 0, None
        self.repo, self.user = Collection(str(tmp / "r.anki2")), Collection(str(tmp / "u.anki2"))
        self.deck = str(tmp / "git" / "Deck.apkg"); os.makedirs(tmp / "git")
        self.a, self.b = self.add(self.repo, "A", ["deck::one"]), self.add(self.repo, "B", ["deck::two"])

    def add(self, col, front, tags=(), deck="Repo deck::sub", kind=None):
        nt = kind or (col.models.by_name("Basic") if col is self.repo else col.models.get(self.repo.models.by_name("Basic")["id"]))
        n = col.new_note(nt); n["Front"], n["Back"], n.tags = front, "back", list(tags)
        col.add_note(n, col.decks.id(deck)); return n

    def export(self):
        self.repo.export_anki_package(out_path=self.deck, limit=DeckIdLimit(self.repo.decks.id("Repo deck")),
            options=ExportAnkiPackageOptions(with_scheduling=False, with_deck_configs=False, with_media=True, legacy=True))

    def mine(self, note):
        nid = self.user.db.scalar("select id from notes where guid = ?", note.guid)
        return nid and self.user.get_note(nid)

    def pull(self, export=True, theirs=(), base="auto"):
        self.n += 1
        if export: self.export()
        shipped = package.inspect(self.deck, str(self.tmp / "x"))
        base = self.base if base == "auto" else base
        state = package.load_state(self.user); state["repos"] = {"o/r": {"decks": {"d": {"sha": str(self.n)}}}}
        self.conflicts = package.find_conflicts(self.user, shipped, base)
        _, r = package.install(self.user, self.deck, shipped, base,
            lambda c: package.save_state(c, state, undoable=True), frozenset(theirs))
        package.save_base(str(self.tmp / "bases"), str(self.n), shipped.base)
        self.base = package.load_base(str(self.tmp / "bases"), str(self.n))
        return r

    def edit(self, col, note, seconds, **kw):
        note.load()
        if "front" in kw: note["Front"] = kw["front"]
        if "back" in kw: note["Back"] = kw["back"]
        if "tags" in kw: note.tags = kw["tags"]
        col.update_note(note); col.db.execute("update notes set mod=mod+? where id=?", seconds, note.id)

    def theirs(self, note, seconds=100, **kw): self.edit(self.repo, note, seconds, **kw)
    def ours(self, note, seconds=0, **kw): self.edit(self.user, self.mine(note), seconds, **kw)

    # sending and folding in, using the real files
    def sent(self):
        p = self.tmp / "git" / "local-edits" / "Deck.json"
        return edits.parse(p.read_bytes() if p.exists() else None)
    def changes(self, others=()): return edits.find_changes(self.user, self.base, self.sent(), set(others))[0]
    def send(self, changes=None):
        changes = self.changes() if changes is None else changes
        after = edits.merge_into(self.sent(), changes)
        d = self.tmp / "git" / "local-edits"; os.makedirs(d / "media", exist_ok=True)
        (d / "Deck.json").write_bytes(edits.dump("Deck.apkg", after))
        data, missing = edits.read_media(self.user.media.dir(), changes); assert not missing
        for k, v in data.items(): (d / "media" / k).write_bytes(v)
    def fold(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["x", self.deck]); apply_edits.main()


@pytest.fixture
def w(tmp_path):
    x = World(tmp_path); yield x
    x.repo.close(); x.user.close()


# Updates -------------------------------------------------------------------

def test_update_keeps_history_and_tags(w):
    assert w.pull().new == 2
    card = w.mine(w.a).cards()[0]
    w.user.db.execute("update cards set type=2, queue=2, ivl=37, reps=9, flags=3 where id=?", card.id)
    w.ours(w.a, tags=["deck::one", "marked", "leech", "my::tag"])
    w.theirs(w.a, front="A2", tags=["deck::renamed"])
    r = w.pull(); assert (r.new, r.updated, r.kept, r.dropped) == (0, 1, [], [])
    n = w.mine(w.a); assert n["Front"] == "A2"
    assert set(n.tags) == {"deck::renamed", "marked", "leech", "my::tag"}
    c = n.cards()[0]; assert (c.id, c.ivl, c.reps, c.flags) == (card.id, 37, 9, 3)

def test_removed_tag_stays_removed(w):
    w.pull(); w.ours(w.a, tags=[]); w.theirs(w.a, front="A2"); w.pull()
    assert w.mine(w.a).tags == [] and w.mine(w.a)["Front"] == "A2"

@pytest.mark.parametrize("late", ["mine", "theirs"])
def test_different_fields_merge(w, late):
    w.pull(); w.ours(w.a, 500 if late == "mine" else 0, back="my back"); w.theirs(w.a, front="their front")
    r = w.pull(); n = w.mine(w.a)
    assert (n["Front"], n["Back"]) == ("their front", "my back") and not w.conflicts and r.kept == []

@pytest.mark.parametrize("late", ["mine", "theirs"])
@pytest.mark.parametrize("pick", ["mine", "theirs"])
def test_conflict(w, late, pick):
    w.pull(); w.ours(w.a, 500 if late == "mine" else 0, front="mine"); w.theirs(w.a, front="theirs")
    r = w.pull(theirs=[(w.a.guid, 0)] if pick == "theirs" else [])
    assert [(c.name, c.mine, c.theirs) for c in w.conflicts] == [("Front", "mine", "theirs")]
    assert w.mine(w.a)["Front"] == pick and bool(r.kept) == (pick == "mine")
    assert [c.kind for c in w.changes()] == (["edit"] if pick == "mine" else [])

def test_same_edit_on_both_sides_is_no_conflict(w):
    w.pull(); w.ours(w.a, front="same"); w.theirs(w.a, front="same"); w.pull()
    assert not w.conflicts and not w.changes()

def test_no_record_of_last_version_uses_dates(w):
    w.pull(); w.ours(w.a, 500, front="mine"); w.theirs(w.a, front="x"); w.theirs(w.b, front="B2", tags=["new"])
    r = w.pull(base=None)
    assert w.mine(w.a)["Front"] == "mine" and len(r.kept) == 1
    assert w.mine(w.b)["Front"] == "B2" and set(w.mine(w.b).tags) == {"new", "deck::two"}

def test_deleted_here_stays_deleted(w):
    w.pull(); w.user.remove_notes([w.mine(w.a).id]); w.theirs(w.a, front="A2"); w.add(w.repo, "C")
    r = w.pull(); assert not w.mine(w.a) and r.new == 1

def test_removed_from_repo_is_kept_and_not_offered_as_new(w):
    w.pull(); nid = w.mine(w.b).id; w.repo.remove_notes([w.b.id])
    assert w.pull().dropped == [nid] and w.mine(w.b)
    assert w.changes() == []
    assert w.pull().dropped == [] and w.changes() == []

def test_changed_fields_stop_first(w):
    w.pull(); nt = w.repo.models.by_name("Basic")
    w.repo.models.add_field(nt, w.repo.models.new_field("Extra")); w.repo.models.update_dict(nt)
    w.theirs(w.a, front="A2"); mod = w.user.mod
    with pytest.raises(package.DeckChanged, match="Basic"): w.pull()
    assert w.mine(w.a)["Front"] == "A" and w.user.mod == mod
    w.user.import_anki_package(ImportAnkiPackageRequest(package_path=w.deck,
        options=ImportAnkiPackageOptions(merge_notetypes=True, update_notes=1, update_notetypes=1)))
    assert w.mine(w.a)["Front"] == "A2"; w.pull(export=False); assert not w.changes()

def test_undo_is_one_step(w):
    w.pull(); w.ours(w.a, 500, back="mine"); w.theirs(w.a, front="A2"); w.add(w.repo, "C"); w.pull()
    sha = lambda: package.load_state(w.user)["repos"]["o/r"]["decks"]["d"]["sha"]
    assert sha() == "2"; w.user.undo(); n = w.mine(w.a)
    assert sha() == "1" and w.user.note_count() == 2 and (n["Front"], n["Back"]) == ("A", "mine")

def test_failure_rolls_back(w):
    w.pull(); w.theirs(w.a, front="A2"); w.add(w.repo, "C"); w.export()
    s = package.inspect(w.deck, str(w.tmp / "x"))
    def boom(c): raise RuntimeError("disk full")
    with pytest.raises(RuntimeError): package.install(w.user, w.deck, s, w.base, boom)
    assert w.user.note_count() == 2 and w.mine(w.a)["Front"] == "A"

def test_repo_picture_arrives_even_when_my_note_is_newer(w):
    w.pull(); w.ours(w.a, 500, back="mine")
    w.repo.media.write_data("new.png", PNG); w.theirs(w.a, front='A <img src="new.png">'); w.pull()
    assert "new.png" in w.mine(w.a)["Front"] and w.user.media.have("new.png") and w.mine(w.a)["Back"] == "mine"
    assert [c.entry["fields"].keys() for c in w.changes()] == [{"Back"}]

def test_picture_anki_renames_is_not_my_edit(w):
    w.user.media.write_data("p.png", b"a different picture")
    w.repo.media.write_data("p.png", PNG); w.theirs(w.a, front='<img src="p.png">'); w.pull()
    assert 'src="p.png"' not in w.mine(w.a)["Front"] and w.changes() == []
    w.theirs(w.a, 200, back="b2"); w.pull(); assert not w.conflicts and w.changes() == []


# Sending ---------------------------------------------------------------------

def test_nothing_to_send(w): w.pull(); assert w.changes() == []

def test_reviews_and_personal_tags_are_not_sent(w):
    w.pull(); w.ours(w.a, tags=["deck::one", "Marked", "leech"])
    w.user.db.execute("update cards set ivl=5, flags=2, queue=-1"); assert w.changes() == []

def test_other_decks_are_not_sent(w):
    w.pull(); w.add(w.user, "private", deck="Mine"); other = w.add(w.user, "from another repo deck")
    assert [c.title for c in w.changes([other.guid])] == []

def test_note_type_not_in_deck_is_reported(w):
    w.pull(); n = w.user.new_note(w.user.models.by_name("Cloze")); n.fields[0] = "{{c1::x}}"
    w.user.add_note(n, w.user.decks.id("Repo deck::sub"))
    assert edits.find_changes(w.user, w.base, {}, set()) == ([], [n.guid])

def test_round_trip(w, monkeypatch):
    w.pull()
    w.user.media.write_data("my pic.png", PNG)
    w.ours(w.a, front='A fixed <img src="my pic.png">', tags=["deck::one", "mine"])
    new = w.add(w.user, "New é & <b>card</b>", ["t"]); w.user.remove_notes([w.mine(w.b).id])
    assert sorted(c.kind for c in w.changes()) == ["add", "delete", "edit"]
    w.send(); assert w.changes() == []
    # editing again after sending replaces the earlier entry, still measured from the deck
    w.ours(w.a, front='A fixed twice <img src="my pic.png">'); c = w.changes(); assert len(c) == 1
    w.send(); assert w.sent()[w.a.guid]["fields"]["Front"]["from"] == "A"
    w.fold(monkeypatch)
    assert w.sent() == {} and os.listdir(w.tmp / "git" / "local-edits" / "media") == []
    fresh = package.inspect(w.deck, str(w.tmp / "y"))
    assert set(fresh.notes) == {w.a.guid, new.guid}
    assert fresh.notes[w.a.guid].fields[0].startswith("A fixed twice") and "my pic.png" in fresh.base.media
    before = w.user.db.all("select guid, flds, tags from notes order by id")
    r = w.pull(export=False)
    assert not w.conflicts and (r.new, r.updated, r.dropped) == (0, 0, []) and w.changes() == []
    assert before == w.user.db.all("select guid, flds, tags from notes order by id")

def test_fold_leaves_edits_the_deck_has_overtaken(w, monkeypatch, capsys):
    w.pull(); w.ours(w.a, front="mine"); w.ours(w.b, front="B mine"); w.send()
    w.theirs(w.a, front="theirs"); w.export(); w.fold(monkeypatch)
    assert list(w.sent()) == [w.a.guid] and "has changed since" in capsys.readouterr().out
    fresh = package.inspect(w.deck, str(w.tmp / "y"))
    assert fresh.notes[w.a.guid].fields[0] == "theirs" and fresh.notes[w.b.guid].fields[0] == "B mine"

def test_kept_edit_is_sent_again_so_it_can_be_folded(w, monkeypatch):
    w.pull(); w.ours(w.a, front="mine"); w.send(); w.theirs(w.a, front="theirs"); w.pull()
    assert w.conflicts and [c.kind for c in w.changes()] == ["edit"]
    w.send(); w.fold(monkeypatch); assert w.sent() == {}
    assert package.inspect(w.deck, str(w.tmp / "y")).notes[w.a.guid].fields[0] == "mine"

def test_take_back(w):
    w.pull(); w.ours(w.a, front="oops"); w.send(); w.ours(w.a, front="A")
    c = w.changes(); assert [x.kind for x in c] == ["withdraw"]
    w.send(c); assert w.sent() == {}

def test_edits_from_another_computer_are_kept(w):
    w.pull(); w.ours(w.a, front="mine")
    theirs = {"zz": {"action": "edit", "fields": {"Front": {"from": "1", "to": "2"}}}}
    assert edits.merge_into(theirs, w.changes()).keys() == {"zz", w.a.guid}

def test_unreadable_edits_file():
    for bad in (b"{", b"[]", b'{"format": 9}', b'{"format": 1, "notes": []}'):
        with pytest.raises(ValueError): edits.parse(bad)

def test_media_outside_the_folder_is_never_read(w):
    c = edits.Change("g", "edit", {}, "", "", ["../r.anki2", "/etc/passwd", ".."])
    assert edits.read_media(w.user.media.dir(), [c]) == ({}, ["..", "../r.anki2", "/etc/passwd"])

def test_old_record_format_is_ignored(tmp_path):
    import gzip
    with gzip.open(tmp_path / "s.json.gz", "wt") as f: json.dump({"g": ["h", ["t"]]}, f)
    assert package.load_base(str(tmp_path), "s") is None and package.load_base(str(tmp_path), None) is None
