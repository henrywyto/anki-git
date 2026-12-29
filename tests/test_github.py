import os
import pytest
from fake_github import FakeGitHub, blob_sha
from anki_git import github
from anki_git.github import GitHubError, RemoteDeck
from anki_git.tokens import Tokens

DATA = b"PK" + os.urandom(700_000)
LFS = b"version https://git-lfs.github.com/spec/v1\n"


@pytest.fixture(autouse=True)
def gh(monkeypatch):
    g = FakeGitHub({"a/B.apkg": DATA, "README.md": b"hi", "big.apkg": LFS})
    monkeypatch.setattr(github, "API", g.url); monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield g
    g.close()

deck = lambda d, size=None: RemoteDeck("d", blob_sha(d), len(d) if size is None else size)

@pytest.mark.parametrize("text", ["o/r", " https://github.com/o/r ", "github.com/o/r.git",
    "https://github.com/o/r/tree/main/decks?x=1", "git@github.com:o/r.git"])
def test_parse(text): assert github.parse_repo(text) == "o/r"

@pytest.mark.parametrize("text", ["", "o", "o/..", "o/a b", "https://evil.com/o/r"])
def test_parse_bad(text):
    with pytest.raises(GitHubError): github.parse_repo(text)

def test_list(): assert list(github.read_repo("o/pub").decks()) == ["a/B.apkg", "big.apkg"]
def test_private(): assert github.read_repo("o/private", "ro").decks()

@pytest.mark.parametrize("repo,token,msg", [("o/private", "", "private, add a token"),
    ("o/private", "bad", "rejected the token"), ("o/limited", "", "hourly limit"),
    ("o/empty", "", "empty"), ("o/none", "x", "token can read")])
def test_errors(repo, token, msg):
    with pytest.raises(GitHubError, match=msg): github.read_repo(repo, token)

@pytest.mark.parametrize("size", [None, 0])
def test_download(tmp_path, size):
    out = tmp_path / "d"; github.download("o/pub", deck(DATA, size), str(out))
    assert out.read_bytes() == DATA

def test_download_damaged(tmp_path, gh):
    gh.blobs[blob_sha(DATA)] = DATA[:-1] + b"?"
    with pytest.raises(GitHubError, match="damaged"): github.download("o/pub", deck(DATA), str(tmp_path / "d"))

def test_lfs(tmp_path):
    with pytest.raises(GitHubError, match="LFS"): github.download("o/pub", deck(LFS), str(tmp_path / "d"))

def test_cancel(tmp_path):
    with pytest.raises(github.Cancelled):
        github.download("o/pub", deck(DATA), str(tmp_path / "d"), progress=lambda a, b: False)

def test_offline(monkeypatch):
    monkeypatch.setattr(github, "API", "http://127.0.0.1:1")
    with pytest.raises(GitHubError, match="internet"): github.read_repo("o/pub")

def test_write_check(gh):
    head = gh.head
    github.check_can_write("o/pub", "rw")
    assert gh.head == head and len(gh.files()) == 3
    for t in ("ro", ""):
        with pytest.raises(GitHubError, match="token"): github.check_can_write("o/pub", t)

def test_commit_keeps_other_files_and_deletes(gh):
    assert github.commit("o/pub", "feat/x", "rw", lambda f: ({"n/é.json": b"1", "README.md": None}, "m"))
    assert gh.files() == {"a/B.apkg": DATA, "big.apkg": LFS, "n/é.json": b"1"} and gh.log == ["m"]

def test_commit_race_rebuilds_on_the_new_files(gh):
    gh.before_ref_update = lambda: gh.put({"other.txt": b"theirs"})
    seen = []
    github.commit("o/pub", "feat/x", "rw", lambda f: (seen.append("other.txt" in f), ({"x": b"1"}, "m"))[1])
    assert seen == [False, True] and gh.files()["other.txt"] == b"theirs" and gh.files()["x"] == b"1"

def test_commit_refused(gh):
    with pytest.raises(GitHubError, match="Read and write"): github.commit("o/pub", "feat/x", "ro", lambda f: ({"x": b"1"}, "m"))
    gh.protected = True
    with pytest.raises(GitHubError, match="protected"): github.commit("o/pub", "feat/x", "rw", lambda f: ({"x": b"1"}, "m"))

def test_commit_nothing(gh): assert github.commit("o/pub", "feat/x", "rw", lambda f: ({}, "m")) is False

def test_tokens(tmp_path):
    t = Tokens(str(tmp_path / "u" / "t.json")); assert t.get("O/R") == ""
    t.set("O/R", "x"); assert t.get("o/r") == "x"
    if os.name == "posix": assert os.stat(t.path).st_mode & 0o77 == 0
    t.set("o/r", ""); assert t.get("o/r") == ""
