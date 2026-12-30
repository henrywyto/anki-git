# anki-git

An Anki add-on that keeps decks in step with GitHub, in both directions.

Point it at any GitHub repo that contains `.apkg` files, public or private, and tick the decks you want. When a deck changes in the repo, anki-git offers to import the new version. If the repo is yours, it can also send your card edits back. Your review history is kept.

Needs Anki 23.12 or later on a computer. Add-ons don't run on phones, but AnkiWeb carries updates to your phone, and edits you make there back to your computer.

## Install

1. Download `anki-git.ankiaddon` from the [latest release](https://github.com/henrywyto/anki-git/releases/latest).
2. Double-click it, or in Anki choose **Tools > Add-ons > Install from file**.
3. Restart Anki.

## Set up

1. Choose **Tools > anki-git > Repos and decks…**
2. Select **Add repo…** and enter `owner/name` or paste a github.com link.
3. Add a GitHub token if you need one:

   | You want to | Token permission |
   | --- | --- |
   | Follow a public repo | No token needed |
   | Follow a private repo | Contents: Read-only |
   | Send edits to your own repo | Contents: Read and write |

4. To send edits, tick **Send my edits to this repo**.
5. Tick the decks you want, then **Save and check now**.

Create a [fine-grained token](https://github.com/settings/personal-access-tokens/new) with access to **only that repo**. It is stored unencrypted in the add-on's folder on your computer, sent only to GitHub, and not synced to AnkiWeb. A read-and-write token can change every file in the repo. Each computer needs the token added once.

## Getting updates

anki-git checks each time Anki starts, after Anki's own sync. You can import, wait, or skip a version. An update:

- **Backs up** your collection first, and stops if the backup fails.
- **Keeps** your scheduling, review history, flags, deck options and tags.
- **Merges field by field.** If you and the repo changed different fields of a note, both changes are kept. If you both changed the same field, you choose.
- **Never deletes** notes, and doesn't bring back notes you deleted.
- **Stops without changing anything** if a deck's fields or card templates have changed, and tells you how to import that version by hand.

Each update is one step in **Edit > Undo**.

## Sending edits

anki-git lists what you changed and you choose what to send: edited text and tags, new notes, new pictures and sounds, and deletions. Deletions start unticked. Reviews, flags, suspended cards and the tags `leech` and `marked` are never sent.

Edits can also go without asking, when Anki starts and after each sync. Deletions still wait for you: use **Send my edits…**

Edits don't rewrite the `.apkg`, which would add the whole deck to the repo's history each time. They go in a small file beside it, `local-edits/<deck name>.json`.

### Adding the edits to the deck

Run this in your copy of the repo, then commit the result:

```
pip install anki
python apply_edits.py path/to/Deck.apkg
```

[`apply_edits.py`](tools/apply_edits.py) changes the deck and removes the edits it has added. If the deck's text changed after an edit was made, it leaves that edit in the file and lists it.

## Limits

- Decks must be under 100 MB and on the repo's default branch. Git LFS isn't supported.
- New notes can be sent only if they use a note type already in the deck.
- Pictures and sounds over 20 MB aren't sent.
- Decks can contain scripts that run when you review. Only follow repos you trust.

## Publishing a deck

Commit an `.apkg` to a repo. No other setup is needed. To publish an update, replace the file under the same name.

Edit existing notes rather than recreating them. Anki recognises a note by its hidden ID, so a recreated note arrives as a new card with no history. Keep the note type's fields and templates the same where you can.

## Development

```
pip install "anki==26.11" pytest requests
pytest tests
python build.py
```

`build.py` writes `anki-git.ankiaddon`.

Every push is tested on Linux, Windows and Mac. To release, raise `human_version` in `anki_git/manifest.json`, rewrite `release-notes.md`, put the same version in `RELEASE` (such as `v2.0.0`) and push to `main`. The release is published once the tests pass.

## Licence

[GNU AGPL v3 or later](LICENSE). Not affiliated with Anki or GitHub.
