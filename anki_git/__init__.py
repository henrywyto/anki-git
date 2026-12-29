# anki-git: keep Anki decks in step with GitHub. Licence: AGPL-3.0-or-later.
from __future__ import annotations

try:
    from aqt import mw
except ImportError:  # running the tests
    mw = None

if mw is not None:
    from . import gui

    gui.setup()
