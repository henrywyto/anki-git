"""Package the add-on as anki-git.ankiaddon."""
import pathlib
import zipfile

root = pathlib.Path(__file__).parent
with zipfile.ZipFile(root / "anki-git.ankiaddon", "w", zipfile.ZIP_DEFLATED) as z:
    for f in sorted((root / "anki_git").glob("*")):
        if f.suffix in (".py", ".json"):
            z.write(f, f.name)
    z.write(root / "LICENSE", "LICENSE")
