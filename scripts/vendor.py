#!/usr/bin/env python3
"""Costruisce il pacchetto e lo consegna ai progetti che lo usano.

    python scripts/vendor.py ../../GymOS/backend ../../TableOS/backend
    python scripts/vendor.py --check ../../GymOS/backend
    python scripts/vendor.py --wheel einvoice-0.13.0-py3-none-any.whl ../../GymOS/backend

Il repository è privato. Invece di dare una credenziale a ogni macchina che installa, ogni
progetto tiene in ``vendor/`` il wheel della versione che ha scelto, e il suo ``pyproject.toml``
ne scrive l'impronta. Computer, CI e contenitori lo trovano nel repository del progetto, che
deve essere privato anche lui.

``--check`` non cambia niente ed esce con 1 se il file, l'impronta o i sorgenti non tornano.
Il perché, i passi e le altre strade sono in ``docs/DISTRIBUTION.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: La cartella del progetto che riceve il wheel.
FOLDER = "vendor"

#: Il requisito, in qualunque forma sia scritto: un tag git, un file, una versione. Non nei commenti.
_REQUIREMENT = re.compile(
    r'^(?P<before>[^#\n]*)"einvoice(?P<extras>\[[^\]"\n]*\])?\s*(?:@|[=<>~!])[^"\n]*"', re.MULTILINE)
#: La stessa dipendenza per ``uv``, che nel lock scrive un percorso relativo solo se la trova qui.
_UV_SOURCE = re.compile(r"^einvoice\s*=\s*\{[^}\n]*\}", re.MULTILINE)
_UV_TABLE = re.compile(r"^\[tool\.uv\.sources\]\n", re.MULTILINE)
_DELIVERED = re.compile(rf"^\{{root:uri\}}/{FOLDER}/(?P<file>[^#]+)#sha256=(?P<digest>[0-9a-f]{{64}})$")


class Refused(Exception):
    """La consegna non si può fare, e il messaggio dice perché."""


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def contents(wheel: Path) -> dict[str, str]:
    """I file del wheel e la loro impronta.

    Senza ``WHEEL`` e ``RECORD``: il primo dice con quale setuptools è stato costruito, e due
    versioni di setuptools dagli stessi sorgenti fanno lo stesso pacchetto.
    """
    with zipfile.ZipFile(wheel) as archive:
        return {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()
                if not name.endswith((".dist-info/WHEEL", ".dist-info/RECORD"))}


# ── costruire ───────────────────────────────────────────────────────────────


def _epoch(root: Path) -> int:
    """Il giorno del rilascio nel registro, in secondi: due costruzioni danno gli stessi byte."""
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    found = re.search(r"^## \[[^\]]+\] — (\d{4}-\d{2}-\d{2})", text, re.MULTILINE)
    day = found.group(1) if found else "2000-01-01"
    return int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())


def _builder(source: Path, out: Path) -> list[str]:
    if uv := shutil.which("uv"):
        return [uv, "build", "--wheel", "--out-dir", str(out), str(source)]
    if importlib.util.find_spec("build"):
        return [sys.executable, "-m", "build", "--wheel", "--outdir", str(out), str(source)]
    return [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(out), str(source)]


def _copy(source: str, target: str) -> str:
    shutil.copyfile(source, target)
    os.chmod(target, 0o644)  # i permessi finiscono nel wheel, e ogni macchina ha i suoi
    return target


def build(root: Path, out: Path) -> Path:
    """Il wheel dei sorgenti di ``root``, senza lasciare niente nella cartella dei sorgenti."""
    with tempfile.TemporaryDirectory() as temporary:
        source = Path(temporary) / "einvoice"
        shutil.copytree(root / "src" / "einvoice", source / "src" / "einvoice", copy_function=_copy,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            _copy(str(root / name), str(source / name))
        done = subprocess.run(_builder(source, out), capture_output=True, text=True,
                              env={**os.environ, "SOURCE_DATE_EPOCH": str(_epoch(root))})
    wheels = sorted(out.glob("einvoice-*.whl"))
    if done.returncode or len(wheels) != 1:
        raise Refused(f"il wheel non si è costruito:\n{(done.stderr or done.stdout).strip()[-1500:]}")
    return wheels[0]


# ── il progetto ─────────────────────────────────────────────────────────────


def _read(project: Path) -> str:
    """Il ``pyproject.toml`` del progetto, se può ricevere un file."""
    path = project / "pyproject.toml"
    if not path.is_file():
        raise Refused(f"{project}: qui non c'è un pyproject.toml")
    text = path.read_text(encoding="utf-8")
    declared = tomllib.loads(text)
    if declared.get("build-system", {}).get("build-backend") != "hatchling.build":
        raise Refused(f"{path}: «{{root:uri}}» lo capisce solo hatchling, e questo progetto si costruisce con altro")
    if len(_REQUIREMENT.findall(text)) != 1:
        raise Refused(f"{path}: il requisito «einvoice @ …» deve esserci una volta sola")
    if not declared.get("tool", {}).get("hatch", {}).get("metadata", {}).get("allow-direct-references"):
        raise Refused(f"{path}: manca allow-direct-references = true in [tool.hatch.metadata]")
    return text


def written(text: str, file: str, sha256: str) -> str:
    """``text`` con il requisito e la sorgente di ``uv`` che puntano a ``vendor/<file>``."""
    text = _REQUIREMENT.sub(
        lambda found: f'{found["before"]}"einvoice{found["extras"] or ""} @ '
                      f'{{root:uri}}/{FOLDER}/{file}#sha256={sha256}"', text)
    line = f'einvoice = {{ path = "{FOLDER}/{file}" }}'
    if _UV_SOURCE.search(text):
        return _UV_SOURCE.sub(line, text)
    if _UV_TABLE.search(text):
        return _UV_TABLE.sub(f"[tool.uv.sources]\n{line}\n", text)
    return (f"{text.rstrip()}\n\n# Lo stesso file del requisito: senza, `uv lock` scrive un percorso assoluto.\n"
            f"[tool.uv.sources]\n{line}\n")


def _ignored_by_git(path: Path) -> bool:
    """Una regola di ``.gitignore`` lascerebbe il file sulla macchina di chi lo consegna."""
    try:
        return subprocess.run(["git", "-C", str(path.parent), "check-ignore", "-q", path.name],
                              capture_output=True).returncode == 0
    except OSError:
        return False


def problems(project: Path, wheel: Path | None = None) -> list[str]:
    """Che cosa non torna fra il requisito, il file consegnato e ``wheel``, i sorgenti di adesso."""
    declared = tomllib.loads(_read(project))
    names = [*declared["project"].get("dependencies", []),
             *(name for group in declared["project"].get("optional-dependencies", {}).values() for name in group)]
    asked = next(name for name in names if re.match(r"einvoice\b", name)).partition("@")[2].strip()
    delivered = _DELIVERED.match(asked)
    if delivered is None:
        return [f"il requisito non è un file consegnato: {asked or 'nessun indirizzo'}"]
    path = project / FOLDER / delivered["file"]
    if not path.is_file():
        return [f"manca {FOLDER}/{path.name}"]
    found = []
    if digest(path) != delivered["digest"]:
        found.append(f"{FOLDER}/{path.name} non ha l'impronta scritta nel requisito")
    others = sorted(p.name for p in path.parent.glob("einvoice-*.whl") if p != path)
    found += [f"di troppo {FOLDER}/{name}" for name in others]
    source = declared.get("tool", {}).get("uv", {}).get("sources", {}).get("einvoice")
    if source != {"path": f"{FOLDER}/{path.name}"}:
        found.append(f"[tool.uv.sources] non punta a {FOLDER}/{path.name}")
    lock = project / "uv.lock"
    if lock.is_file() and f"sha256:{delivered['digest']}" not in lock.read_text(encoding="utf-8"):
        found.append("uv.lock non ha questa impronta: uv lock")
    if _ignored_by_git(path):
        found.append(f"git ignora {FOLDER}/{path.name}: una regola di .gitignore da togliere")
    if wheel is not None:
        mine, theirs = contents(wheel), contents(path)
        changed = sorted(name for name in mine.keys() | theirs.keys() if mine.get(name) != theirs.get(name))
        if changed:
            more = f" e altri {len(changed) - 3}" if len(changed) > 3 else ""
            found.append(f"diverso dai sorgenti di adesso: {', '.join(changed[:3])}{more}")
    return found


def deliver(wheel: Path, project: Path) -> list[str]:
    """Mette ``wheel`` nel progetto e lo scrive nel requisito. Rende ciò che ha cambiato."""
    text = _read(project)
    folder = project / FOLDER
    target = folder / wheel.name
    changed = []
    # Uno stesso contenuto non riscrive il file: il progetto non registra una versione uguale.
    if not target.is_file() or contents(target) != contents(wheel):
        folder.mkdir(exist_ok=True)
        _copy(str(wheel), str(target))
        changed.append(f"{FOLDER}/{target.name}")
    for old in sorted(folder.glob("einvoice-*.whl")):
        if old != target:
            old.unlink()
            changed.append(f"tolto {FOLDER}/{old.name}")
    new = written(text, target.name, digest(target))
    if new != text:
        (project / "pyproject.toml").write_text(new, encoding="utf-8")
        changed.append("pyproject.toml")
    return changed


# ── il comando ──────────────────────────────────────────────────────────────


def _version_problems() -> list[str]:
    spec = importlib.util.spec_from_file_location("release_check", ROOT / "scripts" / "release_check.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return list(module.version_problems(ROOT))


def _next_steps(project: Path) -> list[str]:
    steps = ["uv lock"] if (project / "uv.lock").is_file() else []
    steps.append('uv pip install --python .venv/bin/python --reinstall-package einvoice -e ".[dev]"')
    return [*steps, f"le prove del progetto, poi il commit con {FOLDER}/ dentro"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Consegna il pacchetto ai progetti che lo usano.")
    parser.add_argument("projects", nargs="+", type=Path, metavar="CARTELLA",
                        help="la cartella con il pyproject.toml del progetto")
    parser.add_argument("--check", action="store_true", help="dice se è tutto a posto, senza cambiare niente")
    parser.add_argument("--wheel", type=Path, help="un wheel già costruito, per esempio quello del rilascio")
    args = parser.parse_args(argv)
    failed = False
    with tempfile.TemporaryDirectory() as temporary:
        try:
            if args.wheel is None and (wrong := _version_problems()):
                raise Refused("\n".join(wrong))
            wheel = args.wheel or build(ROOT, Path(temporary))
        except Refused as error:
            print(f"✗ {error}")
            return 1
        print(wheel.name)
        for project in args.projects:
            try:
                if args.check:
                    found = problems(project, wheel)
                    lines = [f"✗ {problem}" for problem in found] or ["a posto"]
                    failed |= bool(found)
                else:
                    changed = deliver(wheel, project)
                    lines = [*changed, *(f"→ {step}" for step in _next_steps(project) if changed)] or ["era già questa"]
            except Refused as error:
                lines, failed = [f"✗ {error}"], True
            print("\n".join([f"\n{project}", *(f"  {line}" for line in lines)]))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
