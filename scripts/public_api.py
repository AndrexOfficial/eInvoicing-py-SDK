#!/usr/bin/env python3
"""La fotografia dell'API pubblica: nomi, firme, campi, valori ammessi, codici, comandi.

    python scripts/public_api.py --check             # rosso se l'API è cambiata
    python scripts/public_api.py --write             # la riscrive, dopo un cambiamento voluto
    python scripts/public_api.py --against OLD.txt   # che cosa si rompe rispetto a un'altra

La fotografia è ``tests/public_api.txt``. Entra nella stessa modifica che cambia l'API, così
chi rivede vede il cambiamento in chiaro. Che cosa è pubblico è scritto in
``docs/STABILITY.md``; qui sotto ci sono i moduli che non lo sono pur senza «_» nel nome.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import difflib
import enum
import functools
import importlib
import inspect
import pkgutil
import sys
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

SNAPSHOT = Path(__file__).resolve().parent.parent / "tests" / "public_api.txt"

#: Moduli interni senza «_» nel nome: si raggiungono da un'altra porta.
INTERNAL = (
    "einvoice.__main__",
    "einvoice.cli",  # pubblico è il comando, descritto in fondo alla fotografia
    "einvoice.mock.",
    "einvoice.simulator.",
    "einvoice.transport.presets.",
)

#: Pubblici, ma senza la promessa di STABILITY.md.
EXPERIMENTAL = ("einvoice.simulator",)

#: I metodi speciali che fanno parte del modo di usare un oggetto.
_PROTOCOLS = frozenset({
    "__add__", "__aenter__", "__aexit__", "__bool__", "__call__", "__contains__", "__enter__",
    "__exit__", "__getitem__", "__iter__", "__len__", "__str__"})

_HEADER = "# API pubblica di einvoice. La scrive scripts/public_api.py --write."


# --- raccolta ------------------------------------------------------------------------


def public_modules() -> list[str]:
    """I moduli pubblici, in ordine alfabetico."""
    package = importlib.import_module("einvoice")
    names = [package.__name__]
    for info in pkgutil.walk_packages(package.__path__, "einvoice."):
        private = any(part.startswith("_") for part in info.name.split("."))
        internal = any(info.name == entry or (entry.endswith(".") and info.name.startswith(entry))
                       for entry in INTERNAL)
        if not private and not internal:
            names.append(info.name)
    return sorted(names)


def exported(module: ModuleType) -> list[str]:
    """``__all__``, oppure i nomi senza «_» definiti nel modulo stesso."""
    declared = getattr(module, "__all__", None)
    if declared is not None:
        return sorted(set(declared))
    names: set[str] = set()
    for node in ast.parse(inspect.getsource(module)).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return sorted(name for name in names if not name.startswith("_"))


# --- descrizione ---------------------------------------------------------------------


def _annotation(value: Any) -> str:
    if value is inspect.Parameter.empty:
        return ""
    text = value if isinstance(value, str) else inspect.formatannotation(value)
    return text.strip("\"'")


def _value(value: Any) -> str:
    """Un valore predefinito scritto in modo uguale su ogni versione di Python."""
    if isinstance(value, enum.Enum):
        return f"{type(value).__name__}.{value.name}"
    if value is None or isinstance(value, bool | int | float | str | bytes | Decimal | date | timedelta):
        return repr(value)
    if isinstance(value, tuple):
        inner = ", ".join(_value(item) for item in value)
        return f"({inner},)" if len(value) == 1 else f"({inner})"
    if isinstance(value, dict | list | set | frozenset) and not value:
        return f"{type(value).__name__}()"
    if inspect.isclass(value) or inspect.isroutine(value):
        return str(getattr(value, "__name__", "..."))
    return f"{type(value).__name__}(...)" if dataclasses.is_dataclass(value) else "..."


def _signature(function: Any) -> str:
    signature = inspect.signature(function)
    parameters = [
        parameter.replace(annotation=inspect.Parameter.empty, default=inspect.Parameter.empty)
        for parameter in signature.parameters.values()]
    text, after_star, seen_positional_only = [], False, False
    for bare, full in zip(parameters, signature.parameters.values(), strict=True):
        if full.kind is full.POSITIONAL_ONLY:
            seen_positional_only = True
        elif seen_positional_only:
            text.append("/")
            seen_positional_only = False
        if full.kind is full.VAR_POSITIONAL:
            after_star = True
        elif full.kind is full.KEYWORD_ONLY and not after_star:
            text.append("*")
            after_star = True
        entry = str(bare)
        annotation = _annotation(full.annotation)
        entry += f": {annotation}" if annotation else ""
        if full.default is not full.empty:
            entry += f" = {_value(full.default)}"
        text.append(entry)
    if seen_positional_only:
        text.append("/")
    returns = _annotation(signature.return_annotation)
    return f"({', '.join(text)})" + (f" -> {returns}" if returns else "")


def _function(name: str, function: Any) -> str:
    prefix = "async def" if inspect.iscoroutinefunction(function) else "def"
    return f"{prefix} {name}{_signature(function)}"


def _is_public_class(cls: type, modules: set[str]) -> bool:
    return cls.__module__ in modules and not cls.__name__.startswith("_")


def _fields(cls: type) -> Iterator[str]:
    """I campi di una dataclass, nell'ordine del costruttore."""
    for item in dataclasses.fields(cls):
        if item.name.startswith("_"):
            continue
        line = f"field {item.name}: {_annotation(item.type)}"
        if item.default is not dataclasses.MISSING:
            line += f" = {_value(item.default)}"
        elif item.default_factory is not dataclasses.MISSING:
            line += f" = {getattr(item.default_factory, '__name__', '...').strip('<>')}()"
        if not item.init:
            line += "  [fuori dal costruttore]"
        elif item.kw_only:
            line += "  [solo per nome]"
        yield line


def _member(name: str, member: Any) -> str | None:
    if isinstance(member, property):
        returns = _annotation(inspect.signature(member.fget).return_annotation) if member.fget else ""
        return f"property {name}: {returns}"
    if isinstance(member, functools.cached_property):
        return f"property {name}: {_annotation(inspect.signature(member.func).return_annotation)}"
    if isinstance(member, classmethod | staticmethod):
        return f"{type(member).__name__} {_function(name, member.__func__)}"
    if inspect.isfunction(member):
        return _function(name, member)
    return None


def _members(cls: type, modules: set[str]) -> Iterator[str]:
    """Metodi, proprietà e attributi: anche quelli ereditati da una base privata."""
    found: dict[str, Any] = {}
    fields = {item.name for item in dataclasses.fields(cls)} if dataclasses.is_dataclass(cls) else set()
    for owner in cls.__mro__:
        if owner is not cls and (_is_public_class(owner, modules) or not owner.__module__.startswith("einvoice")):
            continue
        for name, member in vars(owner).items():
            wanted = not name.startswith("_") or name in _PROTOCOLS
            constructor = name == "__init__" and not dataclasses.is_dataclass(owner)
            if (wanted or constructor) and name not in fields:
                found.setdefault(name, member)
    for name in sorted(found):
        line = _member(name, found[name])
        if line is not None:
            yield line
        elif not name.startswith("__") and not inspect.ismemberdescriptor(found[name]):
            yield f"attribute {name}"


def _named_bases(cls: type, modules: set[str]) -> Iterator[str]:
    """Le basi che chi legge può ritrovare: al posto di una privata del pacchetto,
    che qui non ha una voce, le basi pubbliche che ha a sua volta."""
    for base in cls.__bases__:
        if base.__module__.startswith("einvoice") and not _is_public_class(base, modules):
            yield from _named_bases(base, modules)
        elif base is not object and not base.__name__.startswith("_"):
            yield base.__name__


def _class(name: str, cls: type, modules: set[str]) -> Iterator[str]:
    bases = list(dict.fromkeys(_named_bases(cls, modules)))
    yield f"class {name}({', '.join(bases)})" if bases else f"class {name}"
    if issubclass(cls, enum.Enum):
        for member in cls:
            yield f"  {member.name} = {_value(member.value)}"
        inherited = set(dir(enum.Enum)) | set(cls.__members__)
        for line in _members(cls, modules):
            if line.split("(")[0].split(":")[0].split()[-1] not in inherited:
                yield f"  {line}"
        return
    if dataclasses.is_dataclass(cls):
        yield from (f"  {line}" for line in _fields(cls))
    elif hasattr(cls, "__total__"):
        yield from (f"  field {key}: {_annotation(value)}" for key, value in cls.__annotations__.items())
        return
    yield from (f"  {line}" for line in _members(cls, modules))


def _entry(module: str, name: str, value: Any, modules: set[str]) -> Iterator[str]:
    home = getattr(value, "__module__", None)
    function = inspect.isfunction(inspect.unwrap(value)) if callable(value) else False
    if (function or inspect.isclass(value)) and home != module and home in modules:
        yield f"{name} = {home}.{value.__qualname__}"
    elif inspect.isclass(value):
        yield from _class(name, value, modules)
    elif function:
        yield _function(name, value)
    elif isinstance(value, ModuleType):
        yield f"module {name}"
    else:
        kind = type(value)
        yield f"constant {name}: {kind.__name__}" if kind.__module__ != "typing" else f"type {name}"


def _commands() -> Iterator[str]:
    """Il comando ``einvoice``: sottocomandi e opzioni, perché gli script li usano."""
    parser = importlib.import_module("einvoice.cli").build_parser()
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, command in sorted(action.choices.items()):
            yield f"command {name}"
            for option in command._actions:
                if option.dest != "help":
                    label = " ".join(option.option_strings) or f"<{option.dest}>"
                    needed = " (obbligatoria)" if option.required and option.option_strings else ""
                    yield f"  {label}{needed}"


def _advisory_codes() -> list[str]:
    """I codici degli avvisi (``Advisory.code``): chi integra decide su quelli."""
    root = Path(importlib.import_module("einvoice").__path__[0])
    calls = (node for path in root.rglob("*.py") for node in ast.walk(ast.parse(path.read_text("utf-8")))
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Advisory")
    codes = {call.args[0].value for call in calls if call.args and isinstance(call.args[0], ast.Constant)}
    return [f"advisory {code}" for code in sorted(map(str, codes))]


def snapshot() -> str:
    """La fotografia intera, com'è adesso."""
    modules = public_modules()
    known = set(modules)
    lines = [_HEADER]
    for name in modules:
        module = importlib.import_module(name)
        mark = " sperimentale" if name in EXPERIMENTAL else ""
        lines += ["", f"[{name}]{mark}"]
        for entry in exported(module):
            lines += _entry(name, entry, getattr(module, entry), known)
    lines += ["", "[codici degli avvisi]", *_advisory_codes()]
    lines += ["", "[comando einvoice]", *_commands()]
    return "\n".join(lines) + "\n"


# --- confronto -----------------------------------------------------------------------


def _parse(text: str) -> dict[str, list[str]]:
    """``{"modulo.nome": [descrizione, membri…]}``, senza i moduli sperimentali."""
    entries: dict[str, list[str]] = {}
    section, current = "", ""
    promised = True
    for line in text.splitlines():
        if line.startswith("["):
            section = line[1:line.index("]")]
            promised = not line.endswith("sperimentale")
        elif not promised:
            continue
        elif line.startswith("  "):
            entries[current].append(line.strip())
        elif line and not line.startswith("#"):
            current = f"{section}.{_name_of(line)}"
            entries[current] = [line]
    return entries


def _name_of(line: str) -> str:
    """Il nome descritto da una riga: ``"def f(x)"`` → ``"f"``."""
    head = line.split("(")[0].split(":")[0].split(" = ")[0]
    return head.split()[-1]


def _with_inherited(name: str, entries: dict[str, list[str]]) -> dict[str, str]:
    """I membri di una classe, compresi quelli scritti sotto le sue basi pubbliche."""
    head, *own = entries[name]
    members: dict[str, str] = {}
    bases = head.partition("(")[2].rstrip(")").split(", ") if head.startswith("class ") else []
    for other in entries:
        if other != name and other.rpartition(".")[2] in bases and entries[other][0].startswith("class "):
            members |= _with_inherited(other, entries)
    return members | {_name_of(line): line for line in own}


def _parameters(line: str) -> tuple[list[tuple[str, bool]], dict[str, bool]] | None:
    """``([(posizionale, ha un predefinito)], {solo per nome: ha un predefinito})``."""
    start = line.find("def ")
    if start < 0:
        return None
    try:
        node = ast.parse(line[start:] + ": ...").body[0]
    except SyntaxError:
        return None
    assert isinstance(node, ast.FunctionDef)
    positional = [*node.args.posonlyargs, *node.args.args]
    without = len(positional) - len(node.args.defaults)
    ordered = [(arg.arg, index >= without) for index, arg in enumerate(positional)]
    named = {arg.arg: default is not None
             for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True)}
    return ordered, named


def _broken_call(before: str, after: str) -> str:
    """Perché una chiamata scritta per ``before`` non va più con ``after``. «» se va."""
    old, new = _parameters(before), _parameters(after)
    if old is None or new is None:
        return "" if before == after else "descrizione diversa"
    (old_order, old_named), (new_order, new_named) = old, new
    names = [name for name, _ in new_order]
    if [name for name, _ in old_order] != names[:len(old_order)]:
        return "argomenti posizionali diversi"
    gone = [name for name in old_named if name not in new_named and name not in names]
    if gone:
        return f"argomenti tolti: {', '.join(gone)}"
    known = dict(old_order) | old_named
    needed = [name for name, optional in [*new_order, *new_named.items()]
              if not optional and known.get(name, True)]
    return f"argomenti diventati obbligatori: {', '.join(needed)}" if needed else ""


def _broken_fields(before: list[str], after: list[str]) -> list[str]:
    """I campi tolti o spostati: un oggetto si costruisce anche per posizione."""
    old = [_name_of(line) for line in before if line.startswith("field ")]
    new = [_name_of(line) for line in after if line.startswith("field ")]
    gone = [f"campo tolto: {name}" for name in old if name not in new]
    kept = [name for name in old if name in new]
    moved = kept != new[:len(kept)]
    return gone + (["campi in un altro ordine"] if moved and not gone else [])


def breaking(before: str, after: str) -> list[str]:
    """Le voci di ``before`` che ``after`` non mantiene. Quelle aggiunte non contano."""
    old, new = _parse(before), _parse(after)
    problems: list[str] = []
    for name, lines in old.items():
        if name not in new:
            problems.append(f"{name}: tolto")
            continue
        current = new[name]
        if lines[0].startswith(("def ", "async def ")):
            reason = _broken_call(lines[0], current[0])
            problems += [f"{name}: {reason}"] if reason else []
        problems += [f"{name}: {reason}" for reason in _broken_fields(lines, current)]
        members = _with_inherited(name, new)
        for line in lines[1:]:
            member = _name_of(line)
            if line.startswith("field ") and member in members:
                continue
            if member not in members:
                if not line.startswith("field "):
                    problems.append(f"{name}.{member}: tolto")
            elif "def " in line:
                reason = _broken_call(line, members[member])
                problems += [f"{name}.{member}: {reason}"] if reason else []
    return problems


# --- comando -------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fotografia dell'API pubblica.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="rosso se l'API non è quella fotografata")
    mode.add_argument("--write", action="store_true", help="riscrive la fotografia")
    mode.add_argument("--against", metavar="FILE", help="elenca ciò che si rompe rispetto a FILE")
    args = parser.parse_args(argv)
    current = snapshot()
    if args.write:
        SNAPSHOT.write_text(current, encoding="utf-8")
        print(f"scritto {SNAPSHOT.name}: {current.count(chr(10))} righe")
        return 0
    if args.against:
        problems = breaking(Path(args.against).read_text(encoding="utf-8"), current)
        print("\n".join(problems) or "niente si rompe")
        return 1 if problems else 0
    if args.check:
        saved = SNAPSHOT.read_text(encoding="utf-8")
        if saved == current:
            print("API invariata")
            return 0
        sys.stdout.writelines(difflib.unified_diff(
            saved.splitlines(True), current.splitlines(True), "fotografia", "adesso", n=0))
        problems = breaking(saved, current)
        print("\nSi rompe per chi aggiorna:" if problems else "\nNiente si rompe per chi aggiorna.")
        print("\n".join(f"  {problem}" for problem in problems))
        print("Se il cambiamento è voluto: python scripts/public_api.py --write")
        return 1
    print(current, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
