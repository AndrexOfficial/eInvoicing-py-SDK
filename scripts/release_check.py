#!/usr/bin/env python3
"""I controlli prima di rilasciare una versione. Non rilascia niente.

    python scripts/release_check.py                 # versione, registro, pacchetto privato
    python scripts/release_check.py --tag 0.13.0    # anche il tag
    python scripts/release_check.py --dist dist     # anche i due archivi
    python scripts/release_check.py --notes         # scrive la voce del registro

Esce con 1 ed elenca ciò che non va. Il flusso ``release.yml`` lo lancia prima di costruire
e dopo; ``docs/RELEASING.md`` spiega i passi.
"""

from __future__ import annotations

import argparse
import re
import tarfile
import tomllib
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: PyPI rifiuta un pacchetto con questo classificatore, anche se qualcuno prova a caricarlo.
#: https://packaging.python.org/en/latest/guides/writing-pyproject-toml/#classifiers
PRIVATE = "Private :: Do Not Upload"

#: Ciò che l'archivio dei sorgenti deve contenere, oltre ai moduli.
_IN_THE_SOURCES = ("README.md", "README.it.md", "LICENSE", "CHANGELOG.md", "SECURITY.md", "pyproject.toml",
                   "docs/QUICKSTART.md", "examples/README.md", "tests/public_api.txt",
                   "scripts/public_api.py")
#: Ciò che non deve uscire in nessun archivio: chiavi, documenti emessi, ambienti.
_NEVER = re.compile(r"\.(p12|pfx|pem|key|p7m|env|sqlite3?|pyc)$|(^|/)(\.git|\.venv|__pycache__)/")


def _project(root: Path) -> dict[str, object]:
    with (root / "pyproject.toml").open("rb") as handle:
        return dict(tomllib.load(handle)["project"])


def version_problems(root: Path, tag: str | None = None) -> list[str]:
    """La versione è una sola: pyproject, modulo, tag."""
    declared = str(_project(root)["version"])
    source = (root / "src" / "einvoice" / "__init__.py").read_text(encoding="utf-8")
    found = re.search(r'^__version__ = "([^"]+)"', source, re.MULTILINE)
    imported = found.group(1) if found else "assente"
    problems = []
    if imported != declared:
        problems.append(f"pyproject.toml dice {declared}, einvoice.__version__ {imported}")
    if tag is not None and tag != declared:
        problems.append(f"il tag è {tag}, la versione {declared} (i tag non hanno la «v»)")
    return problems


def changelog_problems(root: Path, today: date | None = None) -> list[str]:
    """La prima voce del registro è questa versione, con il giorno del rilascio."""
    version = str(_project(root)["version"])
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    heading = re.search(r"^## \[([^\]]+)\](?: — (\S+))?", text, re.MULTILINE)
    if heading is None or heading.group(1) != version:
        return [f"la prima voce di CHANGELOG.md non è {version}"]
    try:
        released = date.fromisoformat(heading.group(2) or "")
    except ValueError:
        return [f"CHANGELOG.md: la voce {version} non ha il giorno del rilascio"]
    late = released > (today or date.today())
    return [f"CHANGELOG.md: {version} ha una data futura ({released})"] if late else []


def privacy_problems(root: Path) -> list[str]:
    """Il pacchetto dichiara di essere privato, quindi non finisce su PyPI nemmeno per errore."""
    return [] if PRIVATE in _project(root).get("classifiers", []) else [  # type: ignore[operator]
        f"pyproject.toml: manca il classificatore «{PRIVATE}» (docs/DISTRIBUTION.md)"]


def notes(root: Path) -> str:
    """La voce del registro di questa versione, senza il titolo."""
    version = str(_project(root)["version"])
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    entry = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    return entry.group(1).strip() if entry else ""


def _names(archive: Path) -> list[str]:
    if archive.suffix == ".whl":
        with zipfile.ZipFile(archive) as wheel:
            return wheel.namelist()
    with tarfile.open(archive) as sources:
        # Il primo livello è la cartella «nome-versione».
        return [name.partition("/")[2] for name in sources.getnames() if "/" in name]


def dist_problems(root: Path, folder: Path) -> list[str]:
    """Un wheel e un archivio dei sorgenti, completi e senza niente di troppo."""
    modules = {str(path.relative_to(root / "src")) for path in (root / "src" / "einvoice").rglob("*.py")}
    modules.add("einvoice/py.typed")
    wheels, sources = sorted(folder.glob("*.whl")), sorted(folder.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sources) != 1:
        return [f"in {folder.name} servono un .whl e un .tar.gz: ce ne sono {len(wheels)} e {len(sources)}"]
    in_wheel, in_sources = _names(wheels[0]), _names(sources[0])
    problems = [f"{archive.name}: contiene {name}"
                for archive, names in ((wheels[0], in_wheel), (sources[0], in_sources))
                for name in names if _NEVER.search(name)]
    problems += [f"{wheels[0].name}: manca {name}" for name in sorted(modules - set(in_wheel))]
    problems += [f"{wheels[0].name}: di troppo {name}" for name in in_wheel
                 if not name.startswith("einvoice/") and ".dist-info/" not in name]
    wanted = {*_IN_THE_SOURCES, *(f"src/{name}" for name in modules)}
    problems += [f"{sources[0].name}: manca {name}" for name in sorted(wanted - set(in_sources))]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Controlli prima di rilasciare una versione.")
    parser.add_argument("--tag", help="il tag da cui parte il rilascio")
    parser.add_argument("--dist", type=Path, help="la cartella con il wheel e i sorgenti")
    parser.add_argument("--notes", action="store_true", help="scrive la voce del registro e basta")
    args = parser.parse_args(argv)
    if args.notes:
        print(notes(ROOT))
        return 0
    problems = version_problems(ROOT, args.tag) + changelog_problems(ROOT) + privacy_problems(ROOT)
    if args.dist:
        problems += dist_problems(ROOT, args.dist)
    for problem in problems:
        print(f"✗ {problem}")
    if not problems:
        print("a posto")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
