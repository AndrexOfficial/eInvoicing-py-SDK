"""La documentazione dice il vero: collegamenti, nomi importati, esempi che girano."""
from __future__ import annotations

import ast
import importlib
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_PAGES = sorted([*_ROOT.glob("*.md"), *(_ROOT / "docs").glob("*.md"), *(_ROOT / "examples").glob("*.md")])
#: Il registro racconta le versioni passate: nomi e file possono non esserci più.
_CURRENT = [page for page in _PAGES if page.name != "CHANGELOG.md"]
_REPOSITORY = "https://github.com/AndrexOfficial/eInvoicing-py-SDK/"

_FENCE = re.compile(r"^```(\w*)[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"\]\(([^()\s]+(?:\([^()\s]*\))?)\)")


def _name(page: Path) -> str:
    return str(page.relative_to(_ROOT))


def _blocks(page: Path, language: str) -> list[str]:
    return [body for kind, body in _FENCE.findall(page.read_text(encoding="utf-8")) if kind == language]


def _anchors(page: Path) -> set[str]:
    """Le ancore dei titoli, come le scrive GitHub: minuscole, accenti compresi."""
    found: set[str] = set()
    for title in re.findall(r"^#{1,6}\s+(.+?)\s*#*$", _FENCE.sub("", page.read_text(encoding="utf-8")), re.MULTILINE):
        plain = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title).lower()
        slug = re.sub(r"[^\w\- ]", "", plain).replace(" ", "-")
        found.add(slug if slug not in found else f"{slug}-1")
    return found


def _local_target(page: Path, link: str) -> tuple[Path, str] | None:
    """Il file del repository a cui porta un collegamento, con l'ancora."""
    path, _, anchor = link.partition("#")
    if path.startswith(_REPOSITORY):
        where = re.sub(r"^(blob|tree)/main/?", "", path.removeprefix(_REPOSITORY))
        inside = path.removeprefix(_REPOSITORY).startswith(("blob/", "tree/"))
        return (_ROOT / where, anchor) if inside else None
    if "://" in path or path.startswith("mailto:"):
        return None
    return (page.parent / path if path else page, anchor)


def _broken_links(page: Path, text: str) -> list[str]:
    broken = []
    for link in _LINK.findall(_FENCE.sub("", text)):
        target = _local_target(page, link)
        if target is None:
            continue
        path, anchor = target
        if not path.exists() or (anchor and path.suffix == ".md" and anchor not in _anchors(path)):
            broken.append(link)
    return broken


@pytest.mark.parametrize("page", _CURRENT, ids=_name)
def test_every_link_goes_somewhere(page: Path) -> None:
    assert _broken_links(page, page.read_text(encoding="utf-8")) == []


def test_the_current_changelog_entry_links_to_what_exists() -> None:
    page = _ROOT / "CHANGELOG.md"
    entry = re.split(r"^## \[", page.read_text(encoding="utf-8"), flags=re.MULTILINE)[1]
    assert "docs/ENVIRONMENTS.md" in entry
    assert _broken_links(page, entry) == []


def _imports(source: str) -> Iterator[tuple[str, str]]:
    # «…» sta per gli argomenti che l'esempio lascia fuori.
    source = re.sub(r"(?<=, )…(?=\))", "*...", source).replace("…", "...")
    tree = compile(source, "<doc>", "exec", ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "einvoice":
            yield from ((str(node.module), alias.name) for alias in node.names)


@pytest.mark.parametrize("page", _CURRENT, ids=_name)
def test_python_blocks_are_python_and_import_what_exists(page: Path) -> None:
    missing = [f"{module}.{name}" for language in ("python", "py") for block in _blocks(page, language)
               for module, name in _imports(block) if not hasattr(importlib.import_module(module), name)]
    assert missing == []


#: Le pagine in due lingue: prima l'inglese, poi l'italiano.
_READMES = (_ROOT / "README.md", _ROOT / "README.it.md")
_GUIDES = (_ROOT / "CONTRIBUTING.md", _ROOT / "CONTRIBUTING.it.md")
_in_both_languages = pytest.mark.parametrize("pages", [_READMES, _GUIDES], ids=["README", "CONTRIBUTING"])
#: Pagine i cui blocchi ``python``, uno dopo l'altro, sono un programma. «# → 219.60» è ciò che stampa
#: la riga. Un frammento che da solo non gira (vuole un certificato) è segnato ``py``.
_PROGRAMS = [*_READMES, *(_ROOT / "docs" / name for name in ("QUICKSTART.md", "RECEIVING.md", "REGISTERS.md"))]
_OFFLINE = """import socket
def _refuse(*args, **kwargs):
    raise AssertionError("un esempio della documentazione apre una connessione")
socket.socket.connect = socket.create_connection = socket.getaddrinfo = _refuse
"""


@pytest.mark.parametrize("page", _PROGRAMS, ids=_name)
def test_the_blocks_of_a_page_run_in_order(page: Path, tmp_path: Path) -> None:
    pytest.importorskip("httpx")
    pytest.importorskip("reportlab")
    program = "\n".join(_blocks(page, "python"))
    (tmp_path / "page.py").write_text(_OFFLINE + program, encoding="utf-8")
    clean = {name: value for name, value in os.environ.items() if not name.startswith("EINVOICE_")}
    done = subprocess.run([sys.executable, "-W", "error", "page.py"], cwd=tmp_path, capture_output=True, text=True,
                          timeout=60, env={**clean, "PYTHONPATH": str(_ROOT / "src"), "PYTHONIOENCODING": "utf-8"})
    assert done.returncode == 0, done.stderr
    printed = iter(done.stdout.splitlines())
    promised = re.findall(r"^\s*print\(.*\)\s+# → (.+)$", program, re.MULTILINE)
    assert promised
    for line in promised:
        assert line in printed, f"«{line}» non compare in:\n{done.stdout}"


# ── Le pagine in due lingue ─────────────────────────────────────────────


#: Le parole degli esempi che cambiano con la lingua.
_WORDS = {
    "Dinner": "Cena", "2 of 10 returned": "Reso 2 di 10", "Fitted wardrobe": "Armadio su misura",
    "Motor oil 1 L": "Olio motore 1 L", "user": "utente", "secret": "segreta", "live": "vera",
    "archive": "conservazione", "Coffee": "Caffè",
    "quote.pdf": "preventivo.pdf", "invoice.pdf": "fattura.pdf", "receipt.pdf": "scontrino.pdf",
    "invoice.json": "fattura.json", "received.xml": "ricevuta.xml", "copy.pdf": "copia.pdf",
}


def _code(block: str) -> str:
    """Il programma senza i commenti, con le parole d'esempio in italiano."""
    tree = ast.parse(block)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            node.value = _WORDS.get(node.value, node.value)
    return ast.dump(tree)


def _skeleton(page: Path) -> dict[str, list[Any]]:
    """Ciò che non dipende dalla lingua: titoli, tabelle, elenchi, codice, comandi, collegamenti."""
    prose = _FENCE.sub("", page.read_text(encoding="utf-8"))
    links = (_local_target(page, link) for link in _LINK.findall(prose))
    code = [*_blocks(page, "python"), *_blocks(page, "py")]
    return {
        "headings": [len(marks) for marks in re.findall(r"^(#{1,6})\s", prose, re.MULTILINE)],
        "tables": [line.count("|") for line in prose.splitlines() if line.startswith("|")],
        "lists": re.findall(r"^( *)- ", prose, re.MULTILINE),
        "code": [_code(block) for block in code],
        "results": re.findall(r"# → (.+)$", "\n".join(code), re.MULTILINE),
        "commands": [[_WORDS.get(word, word) for word in re.split(r"\s#", line)[0].split()]
                     for block in _blocks(page, "bash") for line in block.splitlines()],
        "links": [str(target[0].resolve().relative_to(_ROOT)) for target in links
                  if target is not None and target[0].resolve() not in (*_READMES, *_GUIDES)],
    }


@_in_both_languages
def test_the_two_languages_say_the_same_things(pages: tuple[Path, Path]) -> None:
    english, italian = map(_skeleton, pages)
    for part, there in english.items():
        assert italian[part] == there, part


def test_the_numbers_of_the_readmes_come_from_the_code() -> None:
    pytest.importorskip("httpx")
    from einvoice import sdi_codes
    from einvoice.countries import COUNTRY_PROFILES
    from einvoice.i18n import LOCALES
    from einvoice.mock import WORKFLOWS
    from einvoice.pdf import needs_unicode_font
    from einvoice.simulator import simulated_providers
    from einvoice.transport.providers import PROVIDER_PRESETS

    presets = PROVIDER_PRESETS.values()
    ready = sum(preset.endpoints_verified for preset in presets)
    simulated = len(PROVIDER_PRESETS.keys() & simulated_providers().keys())
    digits = [code for code, profile in COUNTRY_PROFILES.items() if profile.tax_id_validation == "checksum"]
    printable = sum(not needs_unicode_font(locale) for locale in LOCALES)
    programs = len([*(_ROOT / "examples").glob("*.py")])
    assert (len(COUNTRY_PROFILES), len(WORKFLOWS), programs) == (30, 10, 8), "numeri scritti a parole nei README"
    kinds = [f"| `{kind}` | {count} |" for kind, count in Counter(preset.kind for preset in presets).items()]
    phrases = {
        "README.md": [
            f"**{len(presets)} platforms**", f"**{len(presets)} presets**, in five categories",
            f"{simulated} platforms out of {len(presets)}", f"Today they are {ready}:",
            f"with the rules of {len(COUNTRY_PROFILES)} countries", "thirty countries, ten routes", "Eight complete programs",
            f"verified for {len(digits)} countries** ({' '.join(sorted(digits))})",
            f"the rejection codes: {len(sdi_codes.SDI_ERRORS)}, each", f"in {len(LOCALES)} languages",
            f"{printable} of the {len(LOCALES)} languages print", *kinds],
        "README.it.md": [
            f"**{len(presets)} piattaforme**", f"**{len(presets)} preset**, in cinque categorie",
            f"{simulated} piattaforme su {len(presets)}", f"Oggi sono {ready}:",
            f"con le regole di {len(COUNTRY_PROFILES)} paesi", "trenta paesi, dieci percorsi", "Otto programmi completi",
            f"verificato per {len(digits)} paesi** ({' '.join(sorted(digits))})",
            f"errore dello scarto: {len(sdi_codes.SDI_ERRORS)}, ognuno", f"in {len(LOCALES)} lingue",
            f"{printable} delle {len(LOCALES)} lingue si stampano", *kinds],
    }
    for page in _READMES:
        text = " ".join(page.read_text(encoding="utf-8").split())
        assert [phrase for phrase in phrases[page.name] if phrase not in text] == []
        named = re.search(rf"(?:Today they are|Oggi sono) {ready}: (.+?)\. (?:Otherwise|Altrimenti)", text)
        assert named and len(re.split(r", | and | e (?=VERI)", named.group(1))) == ready


@_in_both_languages
def test_each_language_leads_to_the_other(pages: tuple[Path, Path]) -> None:
    for page, other in (pages, pages[::-1]):
        head = page.read_text(encoding="utf-8").split("\n## ")[0]
        assert other in {target[0].resolve() for link in _LINK.findall(head)
                         if (target := _local_target(page, link)) is not None}


# ── Come si installa ────────────────────────────────────────────────────


def _project_name() -> str:
    text = (_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    found = re.search(r'^name = "([^"]+)"', text, re.MULTILINE)
    assert found
    return found.group(1)


@pytest.mark.parametrize("page", _CURRENT, ids=_name)
def test_an_install_command_names_the_repository(page: Path) -> None:
    """Il pacchetto è privato, e su PyPI ``einvoice`` è di un altro progetto che installa un modulo con
    lo stesso nome: ogni comando da copiare dice da dove viene, il repository o il file consegnato."""
    name = _project_name()
    known = (f"@ git+{_REPOSITORY.rstrip('/')}", "@ {root:uri}/vendor/")
    asked = [line.strip() for _, body in _FENCE.findall(page.read_text(encoding="utf-8")) for line in body.splitlines()
             # «--reinstall-package einvoice» nomina il pacchetto e non dice dove prenderlo.
             if re.search(rf"(pip install|uv add|dependencies = |^\s*\").*(?<!--reinstall-package )\b{name}\b(?![/-])",
                          line)]
    assert [line for line in asked if not any(address in line for address in known)] == []


def test_the_messages_name_this_project() -> None:
    """«pip install nome[extra]» negli errori: il nome e gli extra sono quelli di pyproject.toml."""
    import tomllib

    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    advised = {(path.name, *found) for path in (_ROOT / "src").rglob("*.py")
               for found in re.findall(r"pip install ([\w.-]+)\[([\w,]+)\]", path.read_text(encoding="utf-8"))}
    assert advised
    wrong = [item for item in sorted(advised)
             if item[1] != project["name"] or set(item[2].split(",")) - set(project["optional-dependencies"])]
    assert wrong == []
